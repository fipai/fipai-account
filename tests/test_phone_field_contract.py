"""手机号字段的口径契约。

手机号不在 auth.User 上，两种绑定方式都认：早期「手机号注册」把手机号写成
username，后来的账号绑在 AccountProfile.phone。

三个地方都曾经只认 username 的一半：

1. ``/api/auth/me/`` 写的是 ``source='username'`` —— 后台建的账号（username 是
   admin / tester 这类标识）会被把用户名当手机号报出去；
2. 成员列表 ``_resolve_member_phone`` 自己实现了一遍同样的口径；
3. 「登录后接受邀请」拿 ``request.user.username`` 去跟邀请上的手机号比 ——
   手机号绑在档案上的账号，明明就是被邀请的那个号码，却报「手机号不一致」。

口径只有一处：``accounts.models.user_phone``。
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from accounts.jwt import issue_token_pair
from accounts.models import AccountProfile, user_phone
from teams.models import Invitation, TeamMember
from tenants.models import Tenant
from tests.support import origin_client


class UserPhoneHelperTest(TestCase):
    """口径本身：先钉住 helper，再钉住各个调用点。"""

    def setUp(self):
        self.user_model = get_user_model()

    def test_returns_empty_for_none(self):
        self.assertEqual(user_phone(None), '')

    def test_reads_profile_phone_when_username_is_not_a_phone(self):
        user = self.user_model.objects.create_user(
            username="admin", password="Passw0rd123"
        )
        AccountProfile.objects.create(user=user, phone="18611921226")
        self.assertEqual(user_phone(user), "18611921226")

    def test_reads_username_when_username_is_a_phone(self):
        user = self.user_model.objects.create_user(
            username="13700000000", password="Passw0rd123"
        )
        self.assertEqual(user_phone(user), "13700000000")

    def test_returns_empty_without_profile_and_without_phone_username(self):
        """没建过档案的账号很常见，取不到就空串，不能抛。"""
        user = self.user_model.objects.create_user(
            username="no-profile", password="Passw0rd123"
        )
        self.assertEqual(user_phone(user), '')


class MeEndpointPhoneTest(TestCase):
    """/api/auth/me/ 的 phone 必须是真手机号，不能是用户名。"""

    def setUp(self):
        self.client = origin_client()
        self.tenant = Tenant.objects.create(
            name="手机号公司", slug="phone-co", status="active", is_active=True,
            type="enterprise", max_users=25,
        )

    def _me(self, user):
        access, _ = issue_token_pair(user, tenant_id=self.tenant.id)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        resp = self.client.get("/api/auth/me/")
        self.assertEqual(resp.status_code, 200)
        return resp.data

    def test_me_reports_the_profile_phone_not_the_username(self):
        user = get_user_model().objects.create_user(
            username="tester", password="Passw0rd123"
        )
        AccountProfile.objects.create(user=user, phone="18611921226")
        TeamMember.objects.create(
            tenant=self.tenant, user=user, role="owner", status="active"
        )

        self.assertEqual(self._me(user)["phone"], "18611921226")

    def test_me_reports_the_username_when_it_is_a_phone(self):
        user = get_user_model().objects.create_user(
            username="13700000000", password="Passw0rd123"
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=user, role="owner", status="active"
        )

        self.assertEqual(self._me(user)["phone"], "13700000000")

    def test_me_reports_empty_when_there_is_no_phone_at_all(self):
        """字段必须仍然在响应里（前端按可选字段处理），值是空串而不是用户名。"""
        user = get_user_model().objects.create_user(
            username="no-phone-user", password="Passw0rd123"
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=user, role="owner", status="active"
        )

        data = self._me(user)
        self.assertIn("phone", data)
        self.assertEqual(data["phone"], '')
        self.assertNotEqual(data["phone"], "no-phone-user")


class AcceptPhoneInvitationTest(TestCase):
    """手机号绑在档案上的账号，必须能接受按手机号发的邀请。"""

    def setUp(self):
        self.client = origin_client()
        self.user_model = get_user_model()
        self.owner = self.user_model.objects.create_user(
            username="phone_owner", email="owner@example.com", password="Passw0rd123"
        )
        self.tenant = Tenant.objects.create(
            name="邀请公司", slug="invite-phone-co", owner=self.owner,
            status="active", is_active=True, type="enterprise", max_users=25,
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.owner, role="owner", status="active"
        )

    def _phone_invitation(self, phone):
        return Invitation.objects.create(
            tenant=self.tenant,
            phone=phone,
            role="member",
            invited_by=self.owner,
            code=f"phone-invite-{phone}",
            expires_at=timezone.now() + timedelta(days=7),
        )

    def test_account_with_profile_phone_can_accept(self):
        """回归：以前拿 username 去比，手机号绑在档案上的账号会被拒。"""
        invitee = self.user_model.objects.create_user(
            username="staff-account", email="staff@example.com", password="Passw0rd123"
        )
        AccountProfile.objects.create(user=invitee, phone="13900000000")
        invitation = self._phone_invitation("13900000000")

        self.client.force_authenticate(user=invitee)
        resp = self.client.post(
            "/api/teams/invitations/accept/",
            {"code": invitation.code},
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(
            TeamMember.objects.filter(
                tenant=self.tenant, user=invitee, status="active"
            ).exists()
        )

    def test_account_with_a_different_phone_is_still_rejected(self):
        """修完不能把闸门放松 —— 号码对不上照样拒。"""
        invitee = self.user_model.objects.create_user(
            username="other-account", email="other@example.com", password="Passw0rd123"
        )
        AccountProfile.objects.create(user=invitee, phone="13911111111")
        invitation = self._phone_invitation("13900000000")

        self.client.force_authenticate(user=invitee)
        resp = self.client.post(
            "/api/teams/invitations/accept/",
            {"code": invitation.code},
            format="json",
        )

        self.assertEqual(resp.status_code, 403)
        self.assertFalse(
            TeamMember.objects.filter(tenant=self.tenant, user=invitee).exists()
        )
