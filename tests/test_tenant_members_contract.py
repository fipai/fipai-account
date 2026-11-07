"""
租户成员列表的字段契约。

门户「团队管理」页面依赖两件事：
1. 移除成员走的是 /api/teams/members/{成员关系 pk}/remove/，
   认的必须是成员关系的 pk，不是人的 user_id；
2. 列表里带出手机号 —— 手机号不在 User 上，可能绑在 username 上，
   也可能绑在账号档案 AccountProfile.phone 上，取不到也不能 500。
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import AccountProfile
from teams.models import TeamMember
from tenants.models import Tenant


class TenantMembersContractTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user_model = get_user_model()
        self.tenant = Tenant.objects.create(
            name="Members Tenant",
            slug="members-tenant",
            domain="members.example.com",
            owner=None,
            status="active",
            is_active=True,
            current_plan="professional",
            max_users=25,
            max_api_calls=50000,
        )
        self.owner = self.user_model.objects.create_user(
            username="owner_user", email="owner@example.com", password="Passw0rd123"
        )
        self.owner_membership = TeamMember.objects.create(
            tenant=self.tenant, user=self.owner, role="owner", status="active"
        )
        self.tenant.owner = self.owner
        self.tenant.save(update_fields=["owner"])

    def _member(self, label, role="member"):
        user = self.user_model.objects.create_user(
            username=f"{label}_user", email=f"{label}@example.com", password="Passw0rd123"
        )
        membership = TeamMember.objects.create(
            tenant=self.tenant, user=user, role=role, status="active"
        )
        return user, membership

    def _members_payload(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(f"/api/tenants/{self.tenant.id}/members/")
        self.assertEqual(response.status_code, 200)
        return {item["user_id"]: item for item in response.data}

    def test_id_is_membership_pk_and_is_accepted_by_remove_endpoint(self):
        user = self.user_model.objects.create_user(
            username="alice_user", email="alice@example.com", password="Passw0rd123"
        )
        # 显式给一个远离 user.id 的 pk：新库里两条自增序列常常刚好对齐，
        # 那样测不出「传错了 id 也照样能删」的问题。
        membership = TeamMember.objects.create(
            id=9001, tenant=self.tenant, user=user, role="member", status="active"
        )

        payload = self._members_payload()
        entry = payload[user.id]

        # id 必须是成员关系 pk，不是人的 id —— 否则移除请求打错记录。
        self.assertEqual(entry["id"], 9001)
        self.assertEqual(entry["id"], membership.id)
        self.assertEqual(entry["user_id"], user.id)
        self.assertNotEqual(entry["id"], entry["user_id"])

        # 拿这个 id 去调移除端点，要能移除掉这一条成员关系。
        response = self.client.post(f"/api/teams/members/{entry['id']}/remove/")
        self.assertEqual(response.status_code, 200)
        membership.refresh_from_db()
        self.assertEqual(membership.status, "disabled")

    def test_phone_is_read_from_profile_when_username_is_not_a_phone(self):
        user, _ = self._member("bob")
        AccountProfile.objects.create(user=user, phone="13900000000")

        entry = self._members_payload()[user.id]
        self.assertEqual(entry["phone"], "13900000000")

    def test_phone_is_read_from_username_when_username_is_a_phone(self):
        user = self.user_model.objects.create_user(
            username="13700000000", email="carol@example.com", password="Passw0rd123"
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=user, role="member", status="active"
        )

        entry = self._members_payload()[user.id]
        self.assertEqual(entry["phone"], "13700000000")

    def test_member_without_profile_still_lists_with_empty_phone(self):
        user, _ = self._member("dave")

        entry = self._members_payload()[user.id]
        self.assertEqual(entry["phone"], "")

    def test_status_is_present_for_the_state_column(self):
        """门户「团队管理」有一列「状态」，后端少这个字段那列就永远空白。"""
        user, membership = self._member("erin")

        entry = self._members_payload()[user.id]
        self.assertEqual(entry["status"], "active")
        self.assertEqual(entry["status"], membership.status)
