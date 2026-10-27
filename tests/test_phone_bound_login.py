"""手机号绑定登录测试

覆盖:账号 username 不是手机号(admin 等),但档案里绑了手机号,
短信验证码登录仍应命中该账号。
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import SMSCode, AccountProfile


class PhoneBoundLoginTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user_model = get_user_model()
        self.phone = '18611921226'
        self.admin = self.user_model.objects.create_user(
            username='admin', password='Passw0rd123', email='admin@fipai.cn',
        )
        AccountProfile.objects.create(
            user=self.admin, account_type='personal', phone=self.phone,
        )

    def _code(self, code='123456', purpose='login'):
        return SMSCode.objects.create(
            phone=self.phone, code=code, purpose=purpose, is_used=False,
            expires_at=timezone.now() + timezone.timedelta(minutes=5),
        )

    def test_login_with_bound_phone_works(self):
        """档案里绑了手机号 → 短信登录命中该账号"""
        self._code()
        resp = self.client.post('/api/auth/login/phone/', {
            'phone': self.phone, 'code': '123456',
        }, format='json')

        self.assertEqual(resp.status_code, 200)
        self.assertIn('access', resp.data)
        self.assertIn('refresh', resp.data)

    def test_code_is_single_use(self):
        """同一条验证码不能重复使用"""
        self._code()
        url = '/api/auth/login/phone/'
        first = self.client.post(url, {'phone': self.phone, 'code': '123456'}, format='json')
        second = self.client.post(url, {'phone': self.phone, 'code': '123456'}, format='json')

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 400)

    def test_send_code_login_allowed_for_bound_phone(self):
        """已绑定手机号允许申请登录验证码"""
        with patch('accounts.views.get_sms_client') as mock_client:
            mock_client.return_value.send_code.return_value = {'code': 0, 'message': 'success'}
            resp = self.client.post('/api/auth/send-code/', {
                'phone': self.phone, 'purpose': 'login',
            }, format='json')

        self.assertEqual(resp.status_code, 200)

    def test_send_code_login_rejected_for_unbound_phone(self):
        """未绑定手机号 → 400"""
        resp = self.client.post('/api/auth/send-code/', {
            'phone': '13800001234', 'purpose': 'login',
        }, format='json')

        self.assertEqual(resp.status_code, 400)

    def test_username_phone_account_still_works(self):
        """历史账号(username 就是手机号)不受影响"""
        phone = '13900002222'
        legacy = self.user_model.objects.create_user(username=phone, password='Passw0rd123')
        SMSCode.objects.create(
            phone=phone, code='123456', purpose='login', is_used=False,
            expires_at=timezone.now() + timezone.timedelta(minutes=5),
        )

        resp = self.client.post('/api/auth/login/phone/', {
            'phone': phone, 'code': '123456',
        }, format='json')

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(legacy.is_active)

    def test_inactive_user_cannot_login_by_phone(self):
        """停用账号不能通过短信登录"""
        self.admin.is_active = False
        self.admin.save(update_fields=['is_active'])
        self._code()

        resp = self.client.post('/api/auth/login/phone/', {
            'phone': self.phone, 'code': '123456',
        }, format='json')

        self.assertEqual(resp.status_code, 400)
