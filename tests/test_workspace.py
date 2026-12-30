"""租户工作台装配 —— 菜单下发、人工决定与权限。"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from subscriptions.models import Subscription, SubscriptionPlan
from teams.models import TeamMember
from tenants.models import Tenant, TenantWorkspace


class TenantWorkspaceApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user_model = get_user_model()
        self.tenant = Tenant.objects.create(
            name="装配测试公司",
            slug="workspace-tenant",
            owner=self._user("owner"),
            status="active",
            is_active=True,
            type="enterprise",
        )
        self.owner = self.tenant.owner
        TeamMember.objects.create(
            tenant=self.tenant, user=self.owner, role="owner", status="active"
        )
        self.admin = self._member("admin", "admin")
        self.member = self._member("member", "member")

        self.other_tenant = Tenant.objects.create(
            name="别家公司",
            slug="workspace-other",
            owner=self._user("other_owner"),
            status="active",
            is_active=True,
            type="enterprise",
        )
        TeamMember.objects.create(
            tenant=self.other_tenant,
            user=self.other_tenant.owner,
            role="owner",
            status="active",
        )

        self.staff = self._user("fde")
        self.staff.is_staff = True
        self.staff.save(update_fields=["is_staff"])

        self.plan = SubscriptionPlan.objects.create(
            product="decisionops",
            tier="basic",
            period="monthly",
            name="智策基础版",
            price=99,
        )
        self._subscribe(self.tenant, self.plan)

    # ---------------------------------------------------------------- helpers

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

    def _subscribe(self, tenant, plan, status="active", days=30):
        return Subscription.objects.create(
            tenant=tenant,
            user=tenant.owner,
            plan=plan,
            status=status,
            start_date=timezone.now(),
            end_date=timezone.now() + timezone.timedelta(days=days),
        )

    def _url(self, tenant=None):
        return f"/api/tenants/{(tenant or self.tenant).id}/workspace/"

    def _get(self, user, tenant=None):
        self.client.force_authenticate(user=user)
        return self.client.get(self._url(tenant))

    def _post(self, user, payload, tenant=None):
        self.client.force_authenticate(user=user)
        return self.client.post(self._url(tenant), payload, format="json")

    def _catalog_item(self, response, key="decisionops.ops"):
        return next(item for item in response.data["catalog"] if item["key"] == key)

    # ---------------------------------------------------------------- 权限矩阵

    def test_member_can_read_but_not_write(self):
        response = self._get(self.member)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["can_edit"])

        write = self._post(self.member, {"modules": {}})
        self.assertEqual(write.status_code, 403)

    def test_owner_and_admin_can_write(self):
        for user in (self.owner, self.admin):
            response = self._post(user, {"modules": {}})
            self.assertEqual(response.status_code, 200, user.username)
            self.assertTrue(response.data["can_edit"])

    def test_outsider_gets_404(self):
        outsider = self._user("outsider")
        self.assertEqual(self._get(outsider).status_code, 404)
        self.assertEqual(self._post(outsider, {"modules": {}}).status_code, 404)

    def test_tenant_isolation(self):
        # 另一个租户的 owner 读不到本租户的工作台。
        self.assertEqual(self._get(self.other_tenant.owner).status_code, 404)

    def test_platform_staff_without_membership_can_read_and_write(self):
        response = self._get(self.staff)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["can_edit"])

        write = self._post(self.staff, {"modules": {"decisionops.ops": {"state": "on"}}})
        self.assertEqual(write.status_code, 200)

    def test_workspace_tenant_list_is_platform_only(self):
        self.client.force_authenticate(user=self.staff)
        listed = self.client.get("/api/tenants/workspace-tenants/")
        self.assertEqual(listed.status_code, 200)
        ids = {row["id"] for row in listed.data}
        self.assertIn(self.tenant.id, ids)
        self.assertIn(self.other_tenant.id, ids)

        self.client.force_authenticate(user=self.owner)
        self.assertEqual(self.client.get("/api/tenants/workspace-tenants/").status_code, 403)

    # ---------------------------------------------------------------- 装配语义

    def test_auto_assembly_follows_subscription(self):
        response = self._get(self.member)
        item = self._catalog_item(response)
        self.assertTrue(item["available"])
        self.assertTrue(item["enabled"])
        self.assertEqual(item["source"], "auto")
        self.assertIsNone(item["state"])
        self.assertIn("embed=1", item["embed_url"])
        self.assertNotIn("token", item["embed_url"])

        enabled_keys = [
            entry["key"] for group in response.data["groups"] for entry in group["items"]
        ]
        self.assertEqual(enabled_keys, ["decisionops.ops"])

    def test_orcha_modules_stay_out_without_subscription(self):
        response = self._get(self.member)
        for key in ("agenticorcha.tasks", "agenticorcha.reviews"):
            item = self._catalog_item(response, key)
            self.assertFalse(item["available"], key)
            self.assertFalse(item["enabled"], key)
        enabled_keys = [
            entry["key"] for group in response.data["groups"] for entry in group["items"]
        ]
        self.assertNotIn("agenticorcha.tasks", enabled_keys)

    def test_orcha_modules_assemble_once_subscribed(self):
        orcha_plan = SubscriptionPlan.objects.create(
            product="agenticorcha",
            tier="basic",
            period="monthly",
            name="奥察基础版",
            price=199,
        )
        self._subscribe(self.tenant, orcha_plan)

        response = self._get(self.member)
        tasks = self._catalog_item(response, "agenticorcha.tasks")
        reviews = self._catalog_item(response, "agenticorcha.reviews")
        for item in (tasks, reviews):
            self.assertTrue(item["available"])
            self.assertTrue(item["enabled"])
            self.assertEqual(item["source"], "auto")
            self.assertTrue(item["embed_url"].startswith("https://orcha.fipai.cn"))
            self.assertIn("embed=1", item["embed_url"])
            self.assertNotIn("token", item["embed_url"])

        # 子模块必须带自己的更长前缀，否则外壳取最长前缀时会被 /tasks 吞掉。
        self.assertEqual(tasks["match_prefixes"], ["/tasks"])
        self.assertEqual(reviews["match_prefixes"], ["/tasks/reviews"])
        self.assertEqual(reviews["embed_url"], "https://orcha.fipai.cn/tasks/reviews?embed=1")

        enabled_keys = [
            entry["key"] for group in response.data["groups"] for entry in group["items"]
        ]
        self.assertEqual(
            enabled_keys, ["decisionops.ops", "agenticorcha.tasks", "agenticorcha.reviews"]
        )

    def test_manual_off_vetoes_and_marks_source(self):
        response = self._post(self.owner, {"modules": {"decisionops.ops": {"state": "off"}}})
        self.assertEqual(response.status_code, 200)
        item = self._catalog_item(response)
        self.assertFalse(item["enabled"])
        self.assertEqual(item["source"], "manual")
        self.assertEqual(item["state"], "off")
        self.assertEqual(response.data["groups"], [])

    def test_lost_subscription_fails_closed_even_when_manual_on(self):
        Subscription.objects.filter(tenant=self.tenant).update(
            status="cancelled", end_date=timezone.now() - timezone.timedelta(days=1)
        )
        response = self._post(self.owner, {"modules": {"decisionops.ops": {"state": "on"}}})
        self.assertEqual(response.status_code, 200)
        item = self._catalog_item(response)
        self.assertFalse(item["available"])
        self.assertFalse(item["enabled"])
        self.assertEqual(response.data["groups"], [])

    def test_expired_subscription_is_not_available(self):
        self._subscribe(self.tenant, self.plan, days=-1)
        Subscription.objects.filter(tenant=self.tenant, status="active").update(
            end_date=timezone.now() - timezone.timedelta(days=1)
        )
        item = self._catalog_item(self._get(self.member))
        self.assertFalse(item["available"])

    def test_member_whitelist_narrows_availability(self):
        membership = TeamMember.objects.get(tenant=self.tenant, user=self.member)
        membership.product_permissions = {"decisionops": {"access": False}}
        membership.save(update_fields=["product_permissions"])

        item = self._catalog_item(self._get(self.member))
        self.assertFalse(item["available"])
        self.assertFalse(item["enabled"])

        # 平台侧仍按公司订阅看全量目录。
        staff_item = self._catalog_item(self._get(self.staff))
        self.assertTrue(staff_item["available"])

    def test_manual_order_and_group_are_applied(self):
        response = self._post(
            self.owner,
            {
                "modules": {
                    "decisionops.ops": {
                        "state": "on",
                        "order": 5,
                        "group": "客户定制",
                        "note": "排产演示用",
                    }
                }
            },
        )
        item = self._catalog_item(response)
        self.assertEqual(item["order"], 5)
        self.assertEqual(item["group"], "客户定制")
        self.assertEqual(item["note"], "排产演示用")
        self.assertEqual([g["key"] for g in response.data["groups"]], ["客户定制"])

    # ---------------------------------------------------------------- 写入校验

    def test_unknown_module_key_is_rejected(self):
        response = self._post(self.owner, {"modules": {"nope.module": {"state": "on"}}})
        self.assertEqual(response.status_code, 400)

    def test_invalid_state_is_rejected(self):
        response = self._post(self.owner, {"modules": {"decisionops.ops": {"state": "maybe"}}})
        self.assertEqual(response.status_code, 400)

    def test_layout_version_increments_and_conflicts(self):
        first = self._post(self.owner, {"modules": {"decisionops.ops": {"state": "on"}}})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.data["layout_version"], 1)

        second = self._post(
            self.owner,
            {"modules": {"decisionops.ops": {"state": "off"}}, "layout_version": 1},
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.data["layout_version"], 2)

        stale = self._post(
            self.owner,
            {"modules": {"decisionops.ops": {"state": "on"}}, "layout_version": 1},
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.data["layout_version"], 2)

        record = TenantWorkspace.objects.get(tenant=self.tenant)
        self.assertEqual(record.layout_version, 2)
        self.assertEqual(record.modules, {"decisionops.ops": {"state": "off"}})
        self.assertEqual(record.updated_by, self.owner)
