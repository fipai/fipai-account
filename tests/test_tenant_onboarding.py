"""公司接入 AI 自运行 —— 接入记录的读写与权限。"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from teams.models import TeamMember
from tenants.models import Tenant, TenantOnboarding


class TenantOnboardingApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user_model = get_user_model()
        self.tenant = Tenant.objects.create(
            name="接入测试公司",
            slug="onboarding-tenant",
            owner=self._user("owner"),
            status="trial",
            is_active=True,
            type="enterprise",
        )
        self.owner = self.tenant.owner
        self.admin = self._member("admin", "admin")
        self.member = self._member("member", "member")
        self.viewer = self._member("viewer", "viewer")
        TeamMember.objects.create(
            tenant=self.tenant, user=self.owner, role="owner", status="active"
        )

    def _user(self, label):
        return self.user_model.objects.create_user(
            username=f"{label}_user",
            email=f"{label}@example.com",
            password="Passw0rd123",
        )

    def _member(self, label, role):
        user = self._user(label)
        TeamMember.objects.create(
            tenant=self.tenant, user=user, role=role, status="active"
        )
        return user

    def _url(self):
        return f"/api/tenants/{self.tenant.id}/onboarding/"

    def _post(self, user, payload):
        self.client.force_authenticate(user=user)
        return self.client.post(self._url(), payload, format="json")

    def _get(self, user):
        self.client.force_authenticate(user=user)
        return self.client.get(self._url())

    def test_owner_can_save_and_read_onboarding(self):
        response = self._post(
            self.owner,
            {
                "path": "existing_company",
                "goal": "把售后工单自动派单",
                "autonomy": "approve",
                "capabilities": ["ops_automation"],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["path"], "existing_company")
        self.assertEqual(response.data["capabilities"], ["ops_automation"])

        record = TenantOnboarding.objects.get(tenant=self.tenant)
        self.assertEqual(record.goal, "把售后工单自动派单")
        self.assertEqual(record.autonomy, "approve")

        again = self._get(self.owner)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.data["goal"], "把售后工单自动派单")

    def test_admin_can_save_but_member_cannot(self):
        payload = {
            "path": "from_zero",
            "goal": "从零做内容运营",
            "autonomy": "assist",
            "capabilities": [],
        }
        self.assertEqual(self._post(self.admin, payload).status_code, 200)

        # 普通成员看得到公司怎么接入，但不能改 —— 公司怎么用 AI 是管理决策。
        self.assertEqual(self._get(self.member).status_code, 200)
        self.assertEqual(self._post(self.member, payload).status_code, 403)
        self.assertEqual(self._post(self.viewer, payload).status_code, 403)

    def test_outlier_cannot_read(self):
        outsider = self._user("outsider")
        self.assertEqual(self._get(outsider).status_code, 404)

    def test_invalid_values_are_rejected(self):
        bad_path = self._post(
            self.owner, {"path": "not-a-path", "autonomy": "approve"}
        )
        self.assertEqual(bad_path.status_code, 400)

        bad_autonomy = self._post(
            self.owner, {"path": "from_zero", "autonomy": "whatever"}
        )
        self.assertEqual(bad_autonomy.status_code, 400)

        bad_caps = self._post(
            self.owner, {"path": "from_zero", "capabilities": "ops_automation"}
        )
        self.assertEqual(bad_caps.status_code, 400)

    def test_tenant_detail_exposes_onboarding(self):
        self._post(self.owner, {"path": "from_zero", "autonomy": "auto"})
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(f"/api/tenants/{self.tenant.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.data["onboarding"])
        self.assertEqual(response.data["onboarding"]["path"], "from_zero")

    def test_missing_onboarding_returns_null(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data)
