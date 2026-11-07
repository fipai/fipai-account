"""
停用租户的数据不应该再从成员侧被读到。

租户停用（cancelled / is_active=False）之后，eligible_tenant_filters()
就不再允许访问它 —— tenants/views.py 的成员/详情都遵守这条。
但 audit 和 invoices 查「我所在的租户」时漏了这个过滤，
于是已停用租户的审计日志和发票申请还能被成员读到。

注意：属于用户自己的记录（user=）不受影响 —— 那是他个人的事，
不是租户的数据。这里只测 tenant_id 那条分支。

可见性口径（第 5 轮收紧）：租户级的数据（发票、审计）只给 owner/admin
和平台运营；普通成员只看得到自己提交/自己操作的那些。
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from audit.models import AuditLog
from invoices.models import InvoiceRequest
from teams.models import TeamMember
from tenants.models import Tenant


class CancelledTenantVisibilityTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user_model = get_user_model()

        self.tenant = Tenant.objects.create(
            name="Cancelling Tenant",
            slug="cancelling-tenant",
            domain="cancelling.example.com",
            owner=None,
            status="active",
            is_active=True,
            current_plan="professional",
            max_users=25,
            max_api_calls=50000,
        )
        self.member = self.user_model.objects.create_user(
            username="member_user", email="member@example.com", password="Passw0rd123"
        )
        self.other = self.user_model.objects.create_user(
            username="other_user", email="other@example.com", password="Passw0rd123"
        )
        # 管理员 —— 租户级数据（发票、审计）只有他看得见
        self.admin = self.user_model.objects.create_user(
            username="admin_user", email="admin@example.com", password="Passw0rd123"
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.member, role="member", status="active"
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.other, role="member", status="active"
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.admin, role="admin", status="active"
        )
        self.client.force_authenticate(user=self.member)

    def _cancel_tenant(self):
        self.tenant.status = "cancelled"
        self.tenant.is_active = False
        self.tenant.save(update_fields=["status", "is_active"])

    def test_audit_log_of_cancelled_tenant_is_hidden_from_admin(self):
        AuditLog.objects.create(
            tenant=self.tenant, user=self.other, action="team_invite"
        )
        self._cancel_tenant()

        self.client.force_authenticate(user=self.admin)
        response = self.client.get("/api/audit/logs/")
        self.assertEqual(response.status_code, 200)
        tenant_scoped = [
            row for row in response.data["results"] if row.get("tenant") == self.tenant.id
        ]
        self.assertEqual(tenant_scoped, [])

    def test_audit_log_of_active_tenant_is_visible_to_admin(self):
        """对照组：租户没停用时，管理员看得到租户的审计日志。"""
        AuditLog.objects.create(
            tenant=self.tenant, user=self.other, action="team_invite"
        )

        self.client.force_authenticate(user=self.admin)
        response = self.client.get("/api/audit/logs/")
        self.assertEqual(response.status_code, 200)
        tenant_scoped = [
            row for row in response.data["results"] if row.get("tenant") == self.tenant.id
        ]
        self.assertEqual(len(tenant_scoped), 1)

        self._cancel_tenant()

        response = self.client.get("/api/audit/logs/")
        tenant_scoped = [
            row for row in response.data["results"] if row.get("tenant") == self.tenant.id
        ]
        self.assertEqual(tenant_scoped, [])

    def test_member_does_not_see_tenant_scoped_audit(self):
        """普通成员看不到别人的租户级操作记录（里面是别人的 IP 与 User-Agent）。"""
        AuditLog.objects.create(
            tenant=self.tenant, user=self.other, action="team_invite"
        )

        response = self.client.get("/api/audit/logs/")
        self.assertEqual(response.status_code, 200)
        tenant_scoped = [
            row for row in response.data["results"] if row.get("tenant") == self.tenant.id
        ]
        self.assertEqual(tenant_scoped, [])

    def test_invoice_request_of_cancelled_tenant_is_hidden_from_admin(self):
        InvoiceRequest.objects.create(
            user=self.other, tenant=self.tenant, title="某某公司", amount="100.00"
        )

        # 对照组：租户还活着时，管理员看得到租户提的发票
        self.client.force_authenticate(user=self.admin)
        response = self.client.get("/api/invoices/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            len([row for row in response.data if row.get("tenant") == self.tenant.id]), 1
        )

        self._cancel_tenant()

        response = self.client.get("/api/invoices/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row for row in response.data if row.get("tenant") == self.tenant.id], []
        )

    def test_member_does_not_see_other_peoples_invoices(self):
        """普通成员只看得见自己提交的那张发票。"""
        InvoiceRequest.objects.create(
            user=self.other, tenant=self.tenant, title="某某公司", amount="100.00"
        )

        response = self.client.get("/api/invoices/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row for row in response.data if row.get("tenant") == self.tenant.id], []
        )

    def test_own_records_stay_visible_after_tenant_cancelled(self):
        """属于用户自己的记录不受租户状态影响。"""
        self._cancel_tenant()
        InvoiceRequest.objects.create(
            user=self.member, tenant=self.tenant, title="某某公司", amount="100.00"
        )

        response = self.client.get("/api/invoices/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            any(row.get("user") == self.member.id for row in response.data)
        )
