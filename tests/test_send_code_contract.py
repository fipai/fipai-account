"""发码接口的契约：落库、限额、回滚。

**为什么单独一个文件**：验证码是 6 位数字、5 分钟内有效 —— 一条「用户没收到、
但库里还留着」的验证码就是一次可爆破的口子。这段逻辑以前**零测试覆盖**：
`test_performance_baseline.py` 里那条「发码性能测试」用 10 位手机号，
被序列化器的正则直接拒掉，连视图都没进去。

锁住的契约：

1. 发码成功 → 验证码落库（用户要用它登录）；
2. **发码失败 → 验证码必须删掉**（用户没收到，库里不能留）；
3. 短信通道未配置 → 503，且不留码；
4. 每天同一个手机号最多 30 次；
5. 未绑定手机号申请登录验证码 → 400，且不留码、不调网关。
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import AccountProfile, SMSCode
from accounts.sms import SMS_DAILY_LIMIT

User = get_user_model()


def _rate_limit(**overrides) -> dict:
    """在现有限流配置上改几项。

    发码的"每日额度"和"发送频率"是两回事：每日额度按手机号算，发送频率按
    来源 IP 和手机号算。要测每日额度，就得先把发送频率放开 —— 否则第二个
    请求就被频率限流挡掉，量到的根本不是每日额度。
    """
    from django.conf import settings

    limits = dict(getattr(settings, 'AUTH_RATE_LIMIT', {}) or {})
    limits.update(overrides)
    return limits


class SendCodeContractTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.raise_request_exception = False
        self.phone = '13800001111'

    def _post(self, phone=None, purpose='register'):
        return self.client.post('/api/auth/send-code/', {
            'phone': phone or self.phone,
            'purpose': purpose,
        }, format='json')

    def test_successful_send_stores_the_code(self):
        """发码成功 → 验证码落库"""
        with patch('accounts.views.get_sms_client') as mock_client:
            mock_client.return_value.send_code.return_value = {'code': 0, 'message': 'success'}
            resp = self._post()

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(SMSCode.objects.filter(phone=self.phone).count(), 1)
        stored = SMSCode.objects.get(phone=self.phone)
        self.assertEqual(stored.purpose, 'register')
        self.assertEqual(len(stored.code), 6)
        self.assertGreater(stored.expires_at, timezone.now())

    def test_failed_send_deletes_the_code(self):
        """**发码失败必须把验证码删掉** —— 用户没收到，库里不能留着一条
        5 分钟内可爆破的登录凭据。"""
        with patch('accounts.views.get_sms_client') as mock_client:
            mock_client.return_value.send_code.return_value = {'code': 1, 'message': 'gateway down'}
            resp = self._post()

        self.assertEqual(resp.status_code, 500)
        self.assertEqual(
            SMSCode.objects.filter(phone=self.phone).count(), 0,
            '发码失败后验证码还留在库里 —— 这条码用户永远收不到，却仍可用于登录',
        )

    def test_unconfigured_channel_returns_503_and_stores_nothing(self):
        """短信通道没配 → 503，且不留码（不能假装成功，用户会一直等短信）"""
        with patch('accounts.views.get_sms_client') as mock_client:
            mock_client.return_value.send_code.return_value = {
                'code': 2, 'message': 'sms_channel_not_configured',
            }
            resp = self._post()

        self.assertEqual(resp.status_code, 503)
        self.assertEqual(SMSCode.objects.filter(phone=self.phone).count(), 0)

    @override_settings(AUTH_RATE_LIMIT=_rate_limit(
        SMS_IP_PER_MINUTE=1000, SMS_IP_PER_HOUR=1000, SMS_PHONE_PER_MINUTE=1000,
    ))
    def test_daily_limit_is_enforced(self):
        """同一个手机号每天最多 SMS_DAILY_LIMIT 次"""
        with patch('accounts.views.get_sms_client') as mock_client:
            mock_client.return_value.send_code.return_value = {'code': 0, 'message': 'success'}
            for _ in range(SMS_DAILY_LIMIT):
                resp = self._post()
                self.assertEqual(resp.status_code, 200)

            resp = self._post()

        self.assertEqual(resp.status_code, 429)
        self.assertEqual(SMSCode.objects.filter(phone=self.phone).count(), SMS_DAILY_LIMIT)

    def test_login_code_for_unbound_phone_is_rejected_early(self):
        """未绑定手机号申请登录验证码 → 400，不落码、不调网关"""
        with patch('accounts.views.get_sms_client') as mock_client:
            resp = self._post(phone='13800002222', purpose='login')

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(SMSCode.objects.filter(phone='13800002222').count(), 0)
        mock_client.assert_not_called()

    def test_login_code_for_bound_phone_is_sent(self):
        """已绑定手机号申请登录验证码 → 200 并落码"""
        user = User.objects.create_user(
            username='sms_bound', email='sms_bound@example.com', password='Passw0rd123',
        )
        AccountProfile.objects.create(
            user=user, account_type='personal', phone=self.phone,
        )

        with patch('accounts.views.get_sms_client') as mock_client:
            mock_client.return_value.send_code.return_value = {'code': 0, 'message': 'success'}
            resp = self._post(purpose='login')

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(SMSCode.objects.filter(phone=self.phone).count(), 1)

    def test_malformed_phone_is_rejected_by_validation(self):
        """手机号格式不对 → 400（性能测试以前一直在测这条早退路径）"""
        with patch('accounts.views.get_sms_client') as mock_client:
            resp = self._post(phone='1380000100')

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(SMSCode.objects.count(), 0)
        mock_client.assert_not_called()
