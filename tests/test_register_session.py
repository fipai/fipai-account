"""注册链路：注册成功就直接给出一个可用的会话。

门户站（home.fipai.cn）注册成功后直接用这里返回的 token 建立会话，
不再让用户注册完再输一次密码。这条链路一旦退化，用户会被弹回登录页，
或者卡在一个"注册成功但进不去"的空状态里。
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from tests.support import origin_client

from accounts.jwt import FIPAccessToken
from accounts.models import SMSCode
from accounts.views import SSO_ACCESS_COOKIE_NAME, SSO_REFRESH_COOKIE_NAME


User = get_user_model()


class RegisterSessionTests(TestCase):
    def setUp(self):
        self.client = origin_client()

    def _make_code(self, phone):
        SMSCode.objects.create(
            phone=phone,
            code='123456',
            purpose='register',
            expires_at=timezone.now() + timezone.timedelta(minutes=10),
        )

    def test_personal_register_returns_a_session_the_portal_can_use(self):
        self._make_code('13800000001')

        response = self.client.post(
            '/api/auth/register/personal/',
            {
                'name': '张三',
                'phone': '13800000001',
                'code': '123456',
                'password': 'Passw0rd123',
                'tos_accepted': True,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 201, response.data)
        access = response.data['access']
        refresh = response.data['refresh']
        self.assertTrue(access)
        self.assertTrue(refresh)
        self.assertEqual(response.data['account_type'], 'personal')
        self.assertIsNotNone(response.data['tenant_id'])

        # SSO cookie 一并下发 —— 跨子域免登录靠它
        self.assertIn(SSO_ACCESS_COOKIE_NAME, response.cookies)
        self.assertIn(SSO_REFRESH_COOKIE_NAME, response.cookies)

        # token 里的 claims 要够门户站建会话用：租户 + 角色
        claims = FIPAccessToken(access)
        self.assertIsNotNone(claims['tenant_id'])
        self.assertEqual(claims['roles'], ['owner'])

        # 这个 access token 真能换到用户资料 —— 门户注册后立刻就要用它
        me = self.client.get(
            '/api/auth/me/', HTTP_AUTHORIZATION=f'Bearer {access}'
        )
        self.assertEqual(me.status_code, 200, me.data)
        self.assertEqual(me.data['username'], '13800000001')
        self.assertEqual(me.data['name'], '张三')
        self.assertEqual(me.data['tenant_id'], response.data['tenant_id'])

    def test_enterprise_register_returns_a_session_the_portal_can_use(self):
        self._make_code('13800000002')

        response = self.client.post(
            '/api/auth/register/enterprise/',
            {
                'name': '李四',
                'phone': '13800000002',
                'code': '123456',
                'password': 'Passw0rd123',
                'tos_accepted': True,
                'company_name': '飞谱智能科技有限公司',
                'uscc': '91310000MA1FL0000X',
                'scale': '1-50',
                'industry': '金融',
            },
            format='json',
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['account_type'], 'enterprise')
        self.assertEqual(response.data['company_name'], '飞谱智能科技有限公司')
        self.assertTrue(response.data['access'])
        self.assertTrue(response.data['refresh'])
        self.assertIn(SSO_ACCESS_COOKIE_NAME, response.cookies)

        claims = FIPAccessToken(response.data['access'])
        self.assertEqual(claims['roles'], ['owner'])
        self.assertIsNotNone(claims['tenant_id'])

    def test_registration_consumes_the_code_so_it_cannot_be_replayed(self):
        self._make_code('13800000003')
        payload = {
            'name': '王五',
            'phone': '13800000003',
            'code': '123456',
            'password': 'Passw0rd123',
            'tos_accepted': True,
        }

        first = self.client.post(
            '/api/auth/register/personal/', payload, format='json'
        )
        self.assertEqual(first.status_code, 201, first.data)

        second = self.client.post(
            '/api/auth/register/personal/', payload, format='json'
        )
        self.assertEqual(second.status_code, 400)
        self.assertIn('验证码', str(second.data))

    def test_register_without_a_valid_code_is_rejected(self):
        response = self.client.post(
            '/api/auth/register/personal/',
            {
                'name': '赵六',
                'phone': '13800000009',
                'code': '123456',
                'password': 'Passw0rd123',
                'tos_accepted': True,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('验证码', str(response.data))
        self.assertFalse(User.objects.filter(username='13800000009').exists())
