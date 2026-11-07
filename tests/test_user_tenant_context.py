"""/api/auth/me/ 返回的租户上下文必须和鉴权实际使用的租户一致。

以前 ``UserSerializer.get_tenant_id`` 直接 ``.first()``：
既没有 ordering（结果取决于数据库返回顺序），也不筛可用租户，
更不管请求上下文里的 JWT tenant_id。
一个用户同时在两个租户里时，前端显示的租户可能和 token 里的不是同一个 ——
显示的租户和实际权限错位，用户会以为自己看的是 A 公司的数据。
"""
from django.contrib.auth import get_user_model
from django.test import TestCase

from accounts.jwt import issue_token_pair
from accounts.serializers import UserSerializer
from teams.models import TeamMember
from tenants.models import Tenant
from tests.support import origin_client


class UserTenantContextTest(TestCase):
    def setUp(self):
        self.client = origin_client()
        self.user = get_user_model().objects.create_user(
            username="multi-tenant-user", password="Passw0rd123"
        )
        self.first = Tenant.objects.create(
            name="第一公司", slug="tenant-first", owner=self.user, status="active"
        )
        self.second = Tenant.objects.create(
            name="第二公司", slug="tenant-second", owner=self.user, status="active"
        )
        for tenant, role in ((self.first, "owner"), (self.second, "admin")):
            TeamMember.objects.create(
                tenant=tenant,
                user=self.user,
                role=role,
                status="active",
                product_permissions={},
            )

    def _authenticate(self, tenant_id):
        access, _ = issue_token_pair(self.user, tenant_id=tenant_id)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        return access

    def test_me_returns_the_tenant_id_from_the_token(self):
        """token 里是第二个租户，返回的就必须是第二个租户。"""
        self._authenticate(self.second.id)

        resp = self.client.get("/api/auth/me/")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["tenant_id"], self.second.id)
        self.assertEqual(resp.data["tenant_name"], self.second.name)

    def test_me_follows_the_tenant_after_switching(self):
        """切换租户后 /auth/me/ 要跟着切，不能还停在旧租户。"""
        self._authenticate(self.first.id)
        self.assertEqual(
            self.client.get("/api/auth/me/").data["tenant_id"], self.first.id
        )

        self._authenticate(self.second.id)
        self.assertEqual(
            self.client.get("/api/auth/me/").data["tenant_id"], self.second.id
        )

    def test_disabled_tenant_is_not_reported_as_the_primary_tenant(self):
        """租户在签发 token 之后被停用，返回的租户不能还是它。

        token 的有效期比租户状态长 —— 运营停用公司之后，手里的 token 还在，
        /auth/me/ 仍会把那个租户报出来，前端就会一直显示一个用不了的租户。
        """
        self._authenticate(self.first.id)

        self.first.is_active = False
        self.first.save(update_fields=["is_active"])

        resp = self.client.get("/api/auth/me/")

        # token 指向的租户已停用 —— 宁可没有租户，也不能给一个用不了的租户。
        self.assertIsNone(resp.data["tenant_id"])
        self.assertIsNone(resp.data["tenant_name"])

    def test_serializer_without_request_context_is_deterministic(self):
        """没有请求上下文时（内部调用），结果必须稳定而不是碰运气。"""
        first_run = UserSerializer(self.user).data
        second_run = UserSerializer(self.user).data

        self.assertEqual(first_run["tenant_id"], second_run["tenant_id"])
        self.assertIn(first_run["tenant_id"], {self.first.id, self.second.id})
