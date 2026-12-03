"""认证限流：密码暴力试、验证码穷举、短信/邮件轰炸。

**为什么这些以前是零防护**：登录失败不计数，验证码校验不计数，发短信只按
手机号算每日额度。三条路都能被脚本打：密码可以一直试，6 位验证码可以穷举
（100 万组合，而它本身就是登录凭据），短信可以换个号群发（轰炸 + 短信费）。

锁住的契约：

1. 密码失败记到**账号**和**IP**两个维度，任一封禁就拒；
2. 登录成功清掉计数（一次误输不能把用户锁在门外）；
3. 单条验证码最多试 N 次，超了这条码作废；
4. 同一标识的验证码失败累计到阈值就锁一段时间；
5. 发短信 / 发邮件按来源 IP 限速；
6. 来源 IP 的认定不能被请求头伪造 —— 否则限流可以自己换桶。
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import AccountProfile, SMSCode
from accounts.rate_limit import (
    SCOPE_PASSWORD_ACCOUNT,
    SCOPE_PASSWORD_IP,
    throttle_key,
)
from fipai.net import client_ip

User = get_user_model()

PHONE = '13800003333'
PASSWORD = 'Passw0rd123'


class _FakeRequest:
    def __init__(self, **meta):
        self.META = meta


class ClientIpTests(TestCase):
    """来源 IP 的认定 —— 认错了整个限流就能被绕过。"""

    def test_prefers_x_real_ip(self):
        request = _FakeRequest(
            HTTP_X_REAL_IP='10.0.0.1',
            HTTP_X_FORWARDED_FOR='1.1.1.1, 10.0.0.1',
            REMOTE_ADDR='172.16.0.1',
        )
        self.assertEqual(client_ip(request), '10.0.0.1')

    def test_uses_the_last_forwarded_hop_not_the_forged_prefix(self):
        """nginx 的 ``$proxy_add_x_forwarded_for`` 是**追加**式的 ——
        客户端自己塞的 X-Forwarded-For 会留在最前面。取第一段等于让攻击者
        自己挑计数桶，所以只认最后一段（nginx 记下的直接来源）。"""
        request = _FakeRequest(
            HTTP_X_FORWARDED_FOR='6.6.6.6, 203.0.113.9',
            REMOTE_ADDR='172.16.0.1',
        )
        self.assertEqual(client_ip(request), '203.0.113.9')

    def test_falls_back_to_remote_addr(self):
        request = _FakeRequest(REMOTE_ADDR='172.16.0.1')
        self.assertEqual(client_ip(request), '172.16.0.1')

    def test_unknown_when_nothing_is_available(self):
        self.assertEqual(client_ip(_FakeRequest()), 'unknown')


class ThrottleKeyTests(TestCase):
    def test_key_does_not_leak_the_identifier(self):
        """限流键会带手机号/邮箱 —— 明文躺在表里等于把用户联系方式送出去。"""
        key = throttle_key('password_account', PHONE)
        self.assertNotIn(PHONE, key)
        self.assertEqual(len(key), 64)

    def test_same_input_gives_same_key(self):
        self.assertEqual(
            throttle_key('password_account', PHONE),
            throttle_key('password_account', PHONE),
        )

    def test_different_input_gives_different_key(self):
        self.assertNotEqual(
            throttle_key('password_account', PHONE),
            throttle_key('password_account', '13800004444'),
        )


class PasswordLoginThrottleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='throttle_victim', email='victim@example.com', password=PASSWORD,
        )
        self.client = APIClient()
        self.client.defaults.update({'HTTP_ORIGIN': 'https://home.fipai.cn'})

    def _login(self, password='wrong-password', ip='203.0.113.10'):
        return self.client.post(
            '/api/auth/login/',
            {'username': 'throttle_victim', 'password': password},
            format='json',
            HTTP_X_REAL_IP=ip,
        )

    def test_repeated_failures_lock_the_account(self):
        """连续失败到阈值 → 之后连**正确**密码也被拒（否则限流只是在拖时间）。"""
        for _ in range(5):
            self.assertEqual(self._login().status_code, 401)

        resp = self._login(password=PASSWORD)
        self.assertEqual(resp.status_code, 429)
        self.assertIn('Retry-After', resp)

    def test_successful_login_clears_the_counter(self):
        self.assertEqual(self._login().status_code, 401)
        self.assertEqual(self._login(password=PASSWORD).status_code, 200)

        # 计数清了 → 又可以再错一次（不会一直卡着）
        self.assertEqual(self._login().status_code, 401)

    def test_ip_dimension_locks_across_different_accounts(self):
        """只按账号限是不够的 —— 换个账号就能一直试。IP 维度要兜住这个。"""
        for i in range(20):
            resp = self.client.post(
                '/api/auth/login/',
                {'username': f'ghost_{i}', 'password': 'wrong'},
                format='json',
                HTTP_X_REAL_IP='203.0.113.77',
            )
            self.assertEqual(resp.status_code, 401)

        resp = self.client.post(
            '/api/auth/login/',
            {'username': 'throttle_victim', 'password': PASSWORD},
            format='json',
            HTTP_X_REAL_IP='203.0.113.77',
        )
        self.assertEqual(resp.status_code, 429)

    def test_account_dimension_is_recorded_per_account(self):
        from accounts.models import AuthThrottle

        self._login()
        key = throttle_key('password_account', 'throttle_victim')
        self.assertTrue(AuthThrottle.objects.filter(scope=SCOPE_PASSWORD_ACCOUNT, key=key).exists())

    def test_a_different_ip_is_not_punished_by_another_ip(self):
        """IP 维度不能连坐 —— 一个 NAT 出口的公司用户不能被别人连累。"""
        for _ in range(5):
            self.assertEqual(self._login(ip='203.0.113.10').status_code, 401)

        # 换个 IP、换个账号 → 不受那个 IP 的失败影响
        User.objects.create_user(
            username='throttle_other', email='other@example.com', password=PASSWORD,
        )
        resp = self.client.post(
            '/api/auth/login/',
            {'username': 'throttle_other', 'password': PASSWORD},
            format='json',
            HTTP_X_REAL_IP='203.0.113.20',
        )
        self.assertEqual(resp.status_code, 200)


class VerificationCodeThrottleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='code_victim', email='code_victim@example.com', password=PASSWORD,
        )
        AccountProfile.objects.create(
            user=self.user, account_type='personal', phone=PHONE,
        )
        self.client = APIClient()

    def _issue_code(self, code='123456'):
        return SMSCode.objects.create(
            phone=PHONE,
            code=code,
            purpose='login',
            expires_at=timezone.now() + timezone.timedelta(minutes=5),
        )

    def _login(self, code):
        return self.client.post(
            '/api/auth/login/phone/',
            {'phone': PHONE, 'code': code},
            format='json',
            HTTP_X_REAL_IP='203.0.113.30',
        )

    def test_correct_code_still_works_after_a_mistake(self):
        self._issue_code()
        self.assertEqual(self._login('000000').status_code, 400)
        self.assertEqual(self._login('123456').status_code, 200)

    def test_code_is_consumed_on_success(self):
        """一条验证码只能用一次 —— 用完再拿它登录必须是失败。"""
        self._issue_code()
        self.assertEqual(self._login('123456').status_code, 200)
        self.assertEqual(self._login('123456').status_code, 400)
        self.assertTrue(SMSCode.objects.get(phone=PHONE).is_used)

    def test_too_many_wrong_attempts_invalidate_the_code(self):
        """试够次数 → 这条码作废，且提示是"重新获取"而不是"验证码不对"。"""
        self._issue_code()
        for _ in range(4):
            self.assertEqual(self._login('000000').status_code, 400)

        resp = self._login('000000')
        self.assertEqual(resp.status_code, 429)
        self.assertIn('重新获取', resp.data['error'])
        # 原来的那条正确码也已经被打掉了 —— 不能留着让它继续被猜。
        self.assertNotEqual(self._login('123456').status_code, 200)

    def test_identifier_is_locked_after_repeated_failures(self):
        """反复失败累计到阈值 → 这个标识直接锁一段时间。

        这条锁不能被"重新申请一条新码"绕过去 —— 换码继续试的失败照样累计。
        """
        for _ in range(10):
            self._issue_code()
            self._login('000000')

        resp = self._login('123456')
        self.assertEqual(resp.status_code, 429)
        self.assertIn('稍后再试', resp.data['error'])

    @override_settings(AUTH_RATE_LIMIT={
        'CODE_MAX_ATTEMPTS': 5, 'CODE_FAILURES': 3,
        'CODE_WINDOW_SECONDS': 900, 'CODE_BLOCK_SECONDS': 900,
    })
    def test_identifier_lock_triggers_before_the_code_is_exhausted(self):
        """标识维度的锁应该先于单条码作废生效（重新申请新码也绕不过去）。"""
        self._issue_code()
        for _ in range(3):
            self._login('000000')
        resp = self._login('123456')
        self.assertEqual(resp.status_code, 429)
        self.assertIn('稍后再试', resp.data['error'])


class SendCodeThrottleTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def _send(self, phone=PHONE, ip='203.0.113.50'):
        with patch('accounts.views.get_sms_client') as mock_client:
            mock_client.return_value.send_code.return_value = {'code': 0, 'message': 'ok'}
            return self.client.post(
                '/api/auth/send-code/',
                {'phone': phone, 'purpose': 'register'},
                format='json',
                HTTP_X_REAL_IP=ip,
            )

    def test_same_phone_cannot_spam_sms(self):
        """同一个手机号一分钟内只能收一条 —— 手滑连点也不该收到两条。"""
        self.assertEqual(self._send().status_code, 200)
        resp = self._send()
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(SMSCode.objects.filter(phone=PHONE).count(), 1)

    def test_ip_dimension_blocks_sms_bombing(self):
        """换个手机号群发短信（轰炸 + 短信费）—— 按来源 IP 也要挡住。"""
        for i in range(3):
            self.assertEqual(self._send(phone=f'1380000{i:04d}').status_code, 200)

        resp = self._send(phone='13800009999')
        self.assertEqual(resp.status_code, 429)
        # 被挡掉的请求不该留下验证码 —— 用户也收不到。
        self.assertFalse(SMSCode.objects.filter(phone='13800009999').exists())

    def test_email_send_is_also_rate_limited(self):
        with patch('accounts.views.send_mail', return_value=1):
            for i in range(3):
                resp = self.client.post(
                    '/api/auth/send-email-code/',
                    {'email': f'bomb{i}@example.com', 'purpose': 'register'},
                    format='json',
                    HTTP_X_REAL_IP='203.0.113.60',
                )
                self.assertEqual(resp.status_code, 200)

            resp = self.client.post(
                '/api/auth/send-email-code/',
                {'email': 'bomb99@example.com', 'purpose': 'register'},
                format='json',
                HTTP_X_REAL_IP='203.0.113.60',
            )
        self.assertEqual(resp.status_code, 429)


class PasswordThrottleCounterTest(TestCase):
    """计数落在哪张表上 —— 落错地方多 worker 下限流会被乘以 worker 数。"""

    def test_failures_are_counted_in_the_shared_table(self):
        from accounts.models import AuthThrottle

        user = User.objects.create_user(
            username='counter_victim', email='counter@example.com', password=PASSWORD,
        )
        client = APIClient()
        client.defaults.update({'HTTP_ORIGIN': 'https://home.fipai.cn'})

        for _ in range(3):
            client.post(
                '/api/auth/login/',
                {'username': 'counter_victim', 'password': 'wrong'},
                format='json',
                HTTP_X_REAL_IP='203.0.113.90',
            )

        key = throttle_key('password_account', 'counter_victim')
        row = AuthThrottle.objects.get(scope=SCOPE_PASSWORD_ACCOUNT, key=key)
        self.assertEqual(row.failures, 3)

        ip_key = throttle_key('password_ip', '203.0.113.90')
        self.assertTrue(
            AuthThrottle.objects.filter(scope=SCOPE_PASSWORD_IP, key=ip_key).exists(),
            'IP 维度也要计数 —— 只按账号限，换个账号就能一直试',
        )
