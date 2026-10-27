"""
SMS 生产配置验证测试

验证:
1. 配置完整性（必填字段存在）
2. Mock 模式不发起真实请求
3. 生产模式正确判断
"""
from unittest.mock import patch, MagicMock
from django.test import TestCase, override_settings
from accounts.sms import AliyunSMS, get_sms_client


class SMSProductionConfigTest(TestCase):
    """SMS 生产配置测试"""

    def test_mock_mode_no_real_request(self):
        """Mock 模式不发起真实请求"""
        config = {
            'access_key_id': 'test_key',
            'access_key_secret': 'test_secret',
            'sign_name': 'FIPAI',
            'template_register': 'SMS_TEST',
            'template_login': 'SMS_TEST',
            'sandbox': True,
        }
        sms = AliyunSMS(config)

        with patch('accounts.sms.AliyunSMS._get_client') as mock_get_client:
            mock_get_client.return_value = MagicMock()
            result = sms.send_code('13800000000', 'register', '123456')

            # 生产语义下 sandbox 必须报"未配置"，不能假装成功
            self.assertEqual(result['code'], 2)
            # 不应该调用真实 client
            mock_get_client.assert_not_called()

    def test_sandbox_mode_detected(self):
        """sandbox=True 时使用 Mock 模式"""
        config = {
            'access_key_id': 'test_key',
            'access_key_secret': 'test_secret',
            'sign_name': 'FIPAI',
            'template_register': 'SMS_TEST',
            'template_login': 'SMS_TEST',
            'sandbox': True,
        }
        sms = AliyunSMS(config)

        with patch('accounts.sms.logger') as mock_logger:
            result = sms.send_code('13800000000', 'register', '123456')
            self.assertEqual(result['code'], 2)
            # 应该记录日志
            mock_logger.info.assert_called()

    def test_sandbox_in_debug_still_succeeds(self):
        """DEBUG 下 sandbox 保持可用，方便本地自测登录流程"""
        config = {
            'access_key_id': '',
            'access_key_secret': '',
            'sign_name': 'FIPAI',
            'template_register': '',
            'template_login': '',
            'sandbox': True,
            'debug_mode': True,
        }
        sms = AliyunSMS(config)
        result = sms.send_code('13800000000', 'register', '123456')
        self.assertEqual(result['code'], 0)
        self.assertTrue(result.get('mock'))

    def test_production_mode_without_credentials(self):
        """生产模式但无凭证时不能假装发送成功"""
        config = {
            'access_key_id': '',
            'access_key_secret': '',
            'sign_name': 'FIPAI',
            'template_register': '',
            'template_login': '',
            'sandbox': False,
        }
        sms = AliyunSMS(config)
        result = sms.send_code('13800000000', 'register', '123456')

        # 无凭证时必须报"未配置"
        self.assertEqual(result['code'], 2)

    def test_get_sms_client_from_settings(self):
        """验证 get_sms_client 从 Django settings 读取配置"""
        with self.settings(
            ALIYUN_SMS_ACCESS_KEY_ID='test_key',
            ALIYUN_SMS_ACCESS_KEY_SECRET='test_secret',
            ALIYUN_SMS_SIGN_NAME='FIPAI',
            ALIYUN_SMS_TEMPLATE_CODE_register='SMS_REGISTER',
            ALIYUN_SMS_TEMPLATE_CODE_login='SMS_LOGIN',
            ALIYUN_SMS_SANDBOX=True,
        ):
            # 清除全局单例
            import accounts.sms
            accounts.sms._sms_client = None

            client = get_sms_client()

            self.assertIsNotNone(client)
            self.assertEqual(client.access_key_id, 'test_key')
            self.assertEqual(client.sandbox, True)


class SMSCodeGenerationTest(TestCase):
    """验证码生成测试"""

    def test_code_length(self):
        """验证码为6位数字"""
        from accounts.sms import generate_code
        code = generate_code()
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())

    def test_code_randomness(self):
        """验证码具有随机性"""
        from accounts.sms import generate_code
        codes = [generate_code() for _ in range(100)]
        # 至少有一些不同的验证码
        unique_codes = set(codes)
        self.assertGreater(len(unique_codes), 90)


class SMSSettingsVisibilityTest(TestCase):
    """模板码必须能在 django.conf.settings 上取到。

    Django 的 Settings 构造器只拷贝 isupper() 为真的属性,属性名里带小写
    后缀会被静默丢弃 —— 症状是"env 里有值、settings 里读不出来"。
    """

    def test_template_code_settings_are_visible(self):
        with self.settings(
            ALIYUN_SMS_TEMPLATE_CODE_REGISTER='SMS_REGISTER',
            ALIYUN_SMS_TEMPLATE_CODE_LOGIN='SMS_LOGIN',
        ):
            from django.conf import settings

            self.assertEqual(settings.ALIYUN_SMS_TEMPLATE_CODE_REGISTER, 'SMS_REGISTER')
            self.assertEqual(settings.ALIYUN_SMS_TEMPLATE_CODE_LOGIN, 'SMS_LOGIN')

    def test_lowercase_names_are_not_used_as_settings_attributes(self):
        """旧的小写属性名不再是 settings 契约的一部分"""
        from django.conf import settings

        self.assertFalse(hasattr(settings, 'ALIYUN_SMS_TEMPLATE_CODE_login'))
        self.assertFalse(hasattr(settings, 'ALIYUN_SMS_TEMPLATE_CODE_register'))

    def test_client_reads_templates_from_settings(self):
        import accounts.sms

        with self.settings(
            ALIYUN_SMS_TEMPLATE_CODE_REGISTER='SMS_REGISTER',
            ALIYUN_SMS_TEMPLATE_CODE_LOGIN='SMS_LOGIN',
        ):
            accounts.sms._sms_client = None
            client = accounts.sms.get_sms_client()
            self.assertEqual(client.template_register, 'SMS_REGISTER')
            self.assertEqual(client.template_login, 'SMS_LOGIN')
