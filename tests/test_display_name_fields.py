"""展示名字段与类型口径的回归测试。

两个独立的坑，都表现为「接口看着正常，字段却是空的」：

1. **DRF 静默丢字段**。``serializers.CharField(source='owner.name', read_only=True)``
   在 Django 默认的 ``auth.User`` 上取不到属性 —— ``User`` 根本没有 ``name``。
   read_only 字段取不到属性时 DRF 抛 ``SkipField``，那个字段直接从响应里消失，
   不报错、不留痕。``owner_name`` / ``invited_by_name`` 都是这么丢的，
   门户「联系管理员」那行因此一直显示不出来。

2. **tenant_type 说的是租户，不是账号**。JWT 里 ``tenant_type`` 原来直接抄
   ``profile.account_type``（注册时选的账号类型），但租户类型是 ``Tenant.type``。
   管理员后台建的个人账号在一个企业租户里很常见，两个值本来就可能不一样。
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from accounts.jwt import issue_token_pair
from accounts.models import AccountProfile, user_display_name
from accounts.serializers import UserSerializer
from teams.models import Invitation, TeamMember
from tenants.models import Tenant
from tenants.serializers import TenantSerializer
from teams.serializers import InvitationSerializer
from tests.support import origin_client


class DisplayNameFieldsTest(TestCase):
    def setUp(self):
        self.client = origin_client()
        self.user = get_user_model().objects.create_user(
            username="owner-user", password="Passw0rd123", first_name="张三"
        )
        AccountProfile.objects.create(
            user=self.user, account_type="personal", display_name="张三（运营）"
        )
        self.tenant = Tenant.objects.create(
            name="示例公司", slug="demo-co", owner=self.user, status="active",
            type="enterprise",
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.user, role="owner", status="active",
            product_permissions={},
        )

    def test_tenant_serializer_returns_owner_name(self):
        """owner_name 必须真的出现在响应里，不能被 DRF 静默丢掉。"""
        data = TenantSerializer(self.tenant).data
        self.assertIn("owner_name", data)
        self.assertEqual(data["owner_name"], "张三（运营）")
        self.assertEqual(data["owner_email"], "")

    def test_tenant_owner_name_falls_back_to_first_name_then_username(self):
        """没有档案显示名时依次退回姓名、用户名。"""
        AccountProfile.objects.filter(user=self.user).update(display_name="")
        # AccountProfile.objects.create(user=self.user) 会把档案缓存进 user 实例，
        # queryset 的 update 改不到那个缓存对象 —— 必须 refresh 清掉缓存再断言。
        self.user.refresh_from_db()
        data = TenantSerializer(self.tenant).data
        self.assertEqual(data["owner_name"], "张三")

        self.user.first_name = ""
        self.user.save(update_fields=["first_name"])
        data = TenantSerializer(self.tenant).data
        self.assertEqual(data["owner_name"], "owner-user")

    def test_tenant_serializer_survives_a_tenant_without_owner(self):
        """owner 是可空字段，没有 owner 的租户不能让整个列表接口 500。"""
        tenant = Tenant.objects.create(
            name="无主公司", slug="no-owner-co", owner=None, status="active",
            type="enterprise",
        )
        data = TenantSerializer(tenant).data
        self.assertEqual(data["owner_name"], "")
        self.assertEqual(data["owner_email"], "")

    def test_invitation_serializer_returns_invited_by_name(self):
        """invited_by_name 同样不能被静默丢掉。"""
        invitation = Invitation.objects.create(
            tenant=self.tenant, invited_by=self.user, email="new@example.com",
            role="member", code="test-invite-code-001",
            expires_at=timezone.now() + timedelta(days=7),
        )
        data = InvitationSerializer(invitation).data
        self.assertIn("invited_by_name", data)
        self.assertEqual(data["invited_by_name"], "张三（运营）")

    def test_user_display_name_helper_never_raises_without_profile(self):
        """没有档案的账号也要能取到展示名（很多账号根本没建过档案）。"""
        bare = get_user_model().objects.create_user(
            username="no-profile", password="Passw0rd123"
        )
        self.assertEqual(user_display_name(bare), "no-profile")
        self.assertEqual(user_display_name(None), "")


class MemberListDisplayNameTest(TestCase):
    """成员列表的姓名必须是真的能显示出来，不能是空串。"""

    def setUp(self):
        self.client = origin_client()
        self.user = get_user_model().objects.create_user(
            username="member-user", password="Passw0rd123", first_name="李四"
        )
        AccountProfile.objects.create(
            user=self.user, account_type="personal", display_name="李四（运营）"
        )
        self.tenant = Tenant.objects.create(
            name="成员公司", slug="member-co", owner=self.user, status="active",
            type="enterprise",
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.user, role="owner", status="active",
            product_permissions={},
        )
        access, _ = issue_token_pair(self.user, tenant_id=self.tenant.id)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    def test_tenant_members_endpoint_shows_the_display_name(self):
        """门户「团队管理」的姓名列取的是这里。"""
        resp = self.client.get(f"/api/tenants/{self.tenant.id}/members/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data[0]["name"], "李四（运营）")

    def test_team_members_endpoint_shows_the_display_name(self):
        resp = self.client.get("/api/teams/members/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data[0]["user_name"], "李四（运营）")

    def test_member_name_falls_back_to_username(self):
        """没设姓名也没建档案的成员，名字那一栏要有东西可显示。"""
        bare = get_user_model().objects.create_user(
            username="bare-member", password="Passw0rd123"
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=bare, role="member", status="active",
            product_permissions={},
        )
        resp = self.client.get(f"/api/tenants/{self.tenant.id}/members/")
        names = {row["name"] for row in resp.data}
        self.assertIn("bare-member", names)


class TenantTypeClaimTest(TestCase):
    """tenant_type 必须是租户的类型，account_type 才是账号的类型。"""

    def setUp(self):
        self.client = origin_client()
        self.user = get_user_model().objects.create_user(
            username="personal-in-corp", password="Passw0rd123"
        )
        AccountProfile.objects.create(user=self.user, account_type="personal")
        self.tenant = Tenant.objects.create(
            name="企业租户", slug="corp-co", owner=self.user, status="active",
            type="enterprise",
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.user, role="owner", status="active",
            product_permissions={},
        )

    def test_tenant_type_claim_follows_the_tenant_not_the_account(self):
        access, _ = issue_token_pair(self.user, tenant_id=self.tenant.id)
        claims = self._decode(access)
        self.assertEqual(claims["tenant_type"], "enterprise")
        self.assertEqual(claims["account_type"], "personal")

    def test_me_returns_both_types(self):
        access, _ = issue_token_pair(self.user, tenant_id=self.tenant.id)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        resp = self.client.get("/api/auth/me/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["tenant_type"], "enterprise")
        self.assertEqual(resp.data["account_type"], "personal")

    def test_me_tenant_type_is_null_without_a_tenant(self):
        bare = get_user_model().objects.create_user(
            username="no-tenant-user", password="Passw0rd123"
        )
        access, _ = issue_token_pair(bare)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        resp = self.client.get("/api/auth/me/")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.data["tenant_type"])

    def test_serializer_without_request_context_is_deterministic(self):
        """没有请求上下文时也要给出确定的租户类型。"""
        data = UserSerializer(self.user).data
        self.assertEqual(data["tenant_type"], "enterprise")

    @staticmethod
    def _decode(token):
        import jwt as pyjwt

        return pyjwt.decode(token, options={"verify_signature": False})
