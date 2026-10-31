from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient


class ProfileUpdateTest(TestCase):
    """PATCH /api/auth/profile/ 必须真的落库,不能返回 200 却什么都没写。

    历史问题:视图用只读的 UserSerializer 做更新(read_only_fields = fields),
    first_name 永远进不了 validated_data,接口照样返回 200 —— 前端提示"保存成功",
    刷新后名字原样。邮箱还会在校验之前被直接写库,且不查重,而登录支持邮箱登录。
    """

    def setUp(self):
        self.client = APIClient()
        self.client.raise_request_exception = False
        self.user_model = get_user_model()
        self.user = self.user_model.objects.create_user(
            username="profile_writer",
            email="profile_writer@example.com",
            password="Passw0rd123",
            first_name="",
        )
        self.client.force_authenticate(user=self.user)

    def test_first_name_is_persisted(self):
        resp = self.client.patch(
            "/api/auth/profile/",
            {"first_name": "张明远"},
            format="json",
        )

        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "张明远")
        self.assertEqual(resp.data["first_name"], "张明远")

    def test_first_name_can_be_cleared(self):
        self.user.first_name = "旧名字"
        self.user.save(update_fields=["first_name"])

        resp = self.client.patch(
            "/api/auth/profile/",
            {"first_name": ""},
            format="json",
        )

        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "")

    def test_email_is_persisted(self):
        resp = self.client.patch(
            "/api/auth/profile/",
            {"email": "profile_new@example.com"},
            format="json",
        )

        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "profile_new@example.com")

    def test_email_taken_by_another_user_is_rejected(self):
        self.user_model.objects.create_user(
            username="other_owner",
            email="taken@example.com",
            password="Passw0rd123",
        )

        resp = self.client.patch(
            "/api/auth/profile/",
            {"email": "taken@example.com"},
            format="json",
        )

        self.assertEqual(resp.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "profile_writer@example.com")

    def test_validation_error_message_is_readable(self):
        """错误信封里的 error 要是人能读的话,不能是 Python 原样 repr。"""
        self.user_model.objects.create_user(
            username="other_owner",
            email="taken@example.com",
            password="Passw0rd123",
        )

        resp = self.client.patch(
            "/api/auth/profile/",
            {"email": "taken@example.com"},
            format="json",
        )

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["code"], "VALIDATION_ERROR")
        self.assertIn("该邮箱已被注册", resp.data["error"])
        self.assertNotIn("ErrorDetail", resp.data["error"])

    def test_keeping_own_email_is_allowed(self):
        resp = self.client.patch(
            "/api/auth/profile/",
            {"email": "profile_writer@example.com"},
            format="json",
        )

        self.assertEqual(resp.status_code, 200)

    def test_invalid_email_format_is_rejected(self):
        resp = self.client.patch(
            "/api/auth/profile/",
            {"email": "not-an-email"},
            format="json",
        )

        self.assertEqual(resp.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "profile_writer@example.com")

    def test_invalid_email_does_not_write_first_name(self):
        """校验失败时不应该有半个字段被写进去。"""
        self.user_model.objects.create_user(
            username="other_owner",
            email="taken@example.com",
            password="Passw0rd123",
        )

        resp = self.client.patch(
            "/api/auth/profile/",
            {"first_name": "不该落库", "email": "taken@example.com"},
            format="json",
        )

        self.assertEqual(resp.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "")

    def test_requires_authentication(self):
        self.client.force_authenticate(user=None)

        resp = self.client.patch(
            "/api/auth/profile/",
            {"first_name": "越权"},
            format="json",
        )

        self.assertEqual(resp.status_code, 401)
