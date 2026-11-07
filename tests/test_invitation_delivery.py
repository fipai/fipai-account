from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from teams.models import Invitation, TeamMember
from tenants.models import Tenant


class InvitationDeliveryTest(TestCase):
    """邀请邮件必须如实报告投递结果。

    console 后端只把邮件打进进程日志,收件人永远收不到,但 send_mail 照样返回
    成功 —— 于是接口回 ok=True,前端告诉用户"邮件已发送",用户一直等一封不存在
    的邮件。这种情况必须报失败。
    """

    def setUp(self):
        self.client = APIClient()
        self.user = get_user_model().objects.create_user(
            username="invite_owner",
            email="owner@example.com",
            password="Passw0rd123",
        )
        self.tenant = Tenant.objects.create(
            name="Invite Tenant",
            slug="invite-tenant",
            owner=self.user,
            status="active",
            is_active=True,
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.user, role="owner", status="active"
        )
        self.client.force_authenticate(user=self.user)

    def _create_invitation(self):
        return self.client.post(
            "/api/teams/invitations/",
            {"tenant_id": self.tenant.id, "email": "invitee@example.com", "role": "member"},
            format="json",
        )

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend", DEBUG=False
    )
    def test_console_backend_reports_delivery_failure(self):
        response = self._create_invitation()

        self.assertEqual(response.status_code, 201)
        delivery = response.data["delivery"]
        self.assertFalse(delivery["ok"])
        self.assertIn("邮件通道未配置", delivery["error"])

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEBUG=False
    )
    def test_real_backend_reports_delivery_success(self):
        response = self._create_invitation()

        self.assertEqual(response.status_code, 201)
        delivery = response.data["delivery"]
        self.assertTrue(delivery["ok"])
        self.assertEqual(delivery["channel"], "email")

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend", DEBUG=False
    )
    def test_failed_delivery_still_creates_the_invitation(self):
        """投递失败不能连带把邀请记录弄丢 —— 邀请码本身是数据。"""
        response = self._create_invitation()

        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["code"])
        self.assertEqual(response.data["email"], "invitee@example.com")

    def test_cancel_marks_invitation_cancelled_not_rejected(self):
        """取消是管理动作,不是被邀人拒绝 —— 两种状态不能混,否则审计记录会说谎。"""
        response = self._create_invitation()
        invitation_id = response.data["id"]

        cancel = self.client.post(f"/api/teams/invitations/{invitation_id}/cancel/")

        self.assertEqual(cancel.status_code, 200)
        invitation = Invitation.objects.get(pk=invitation_id)
        self.assertEqual(invitation.status, "cancelled")

    def test_cancelled_invitation_cannot_be_accepted(self):
        response = self._create_invitation()
        invitation_id = response.data["id"]
        self.client.post(f"/api/teams/invitations/{invitation_id}/cancel/")

        invitee = get_user_model().objects.create_user(
            username="invitee_user",
            email="invitee@example.com",
            password="Passw0rd123",
        )
        self.client.force_authenticate(user=invitee)
        accept = self.client.post(
            "/api/teams/invitations/accept/",
            {"code": response.data["code"]},
            format="json",
        )

        self.assertEqual(accept.status_code, 400)
        self.assertFalse(
            TeamMember.objects.filter(tenant=self.tenant, user=invitee).exists()
        )


class TenantEndpointInvitationDeliveryTest(TestCase):
    """POST /api/tenants/{id}/invite/ 也必须真发信并如实回报。

    这条路径和 /api/teams/invitations/ 用的是同一个模型，但曾经只建记录不发送 ——
    邀请链接除了建邀请的人没人知道。
    """

    def setUp(self):
        self.client = APIClient()
        self.user = get_user_model().objects.create_user(
            username="tenant_invite_owner",
            email="tenant_owner@example.com",
            password="Passw0rd123",
        )
        self.tenant = Tenant.objects.create(
            name="Tenant Invite Tenant",
            slug="tenant-invite-tenant",
            owner=self.user,
            status="active",
            is_active=True,
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.user, role="owner", status="active"
        )
        self.client.force_authenticate(user=self.user)

    def _invite(self):
        return self.client.post(
            f"/api/tenants/{self.tenant.id}/invite/",
            {"email": "tenant-invitee@example.com", "role": "member"},
            format="json",
        )

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend", DEBUG=False
    )
    def test_console_backend_reports_delivery_failure(self):
        response = self._invite()

        self.assertEqual(response.status_code, 201)
        delivery = response.data["delivery"]
        self.assertFalse(delivery["ok"])
        self.assertIn("邮件通道未配置", delivery["error"])

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEBUG=False
    )
    def test_real_backend_reports_delivery_success(self):
        response = self._invite()

        self.assertEqual(response.status_code, 201)
        delivery = response.data["delivery"]
        self.assertTrue(delivery["ok"])
        self.assertEqual(delivery["channel"], "email")

    def test_invitation_record_is_created(self):
        response = self._invite()

        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["code"])
        self.assertTrue(
            Invitation.objects.filter(
                tenant=self.tenant, email="tenant-invitee@example.com"
            ).exists()
        )

    def test_member_of_inactive_tenant_cannot_invite(self):
        """租户停用后不该还能继续拉人。"""
        self.tenant.status = "cancelled"
        self.tenant.is_active = False
        self.tenant.save(update_fields=["status", "is_active"])

        response = self._invite()

        self.assertIn(response.status_code, (403, 404))
        self.assertFalse(
            Invitation.objects.filter(email="tenant-invitee@example.com").exists()
        )
