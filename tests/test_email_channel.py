"""邮件验证码通道测试

console backend 只把邮件打到进程日志，用户收不到。生产环境必须明确报
"通道未配置"，不能回 ok 让人干等。
"""
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import SMSCode


class EmailChannelTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.email = 'admin@fipai.cn'

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend',
        DEBUG=False,
    )
    def test_console_backend_returns_503(self):
        resp = self.client.post('/api/auth/send-email-code/', {
            'email': self.email, 'purpose': 'login',
        }, format='json')

        self.assertEqual(resp.status_code, 503)
        self.assertIn('未配置', resp.data['error'])
        # 没发出去的验证码不能留在库里
        self.assertFalse(SMSCode.objects.filter(email=self.email).exists())

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEBUG=False,
    )
    def test_real_backend_returns_ok(self):
        resp = self.client.post('/api/auth/send-email-code/', {
            'email': self.email, 'purpose': 'login',
        }, format='json')

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data.get('ok'))
        self.assertTrue(SMSCode.objects.filter(email=self.email).exists())
