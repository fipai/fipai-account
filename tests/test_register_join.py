"""老公司流程：凭邀请码注册，直接进入邀请方的公司。

新公司走 register/enterprise（新建租户），老公司走 register/join
（加入已有租户）。这条链路以前是断的 —— 邀请码只在前端显示一下，
后端照样新建一个租户，被邀请的老公司成员还会撞上「统一社会信用代码已注册」。
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from accounts.jwt import build_tenant_claims
from accounts.models import SMSCode
from teams.models import Invitation, TeamMember
from tenants.models import Tenant
from tests.support import origin_client


User = get_user_model()


class RegisterJoinTests(TestCase):
    def setUp(self):
        self.client = origin_client()
        self.owner = User.objects.create_user(
            username='owner_user',
            email='owner@example.com',
            password='Passw0rd123',
        )
        self.tenant = Tenant.objects.create(
            name='示例科技有限公司',
            slug='join-tenant',
            owner=self.owner,
            status='active',
            type='enterprise',
            is_active=True,
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.owner, role='owner', status='active',
        )

    def _make_code(self, identifier, by_phone=True):
        SMSCode.objects.create(
            **({'phone': identifier} if by_phone else {'email': identifier.lower()}),
            code='123456',
            purpose='register',
            expires_at=timezone.now() + timezone.timedelta(minutes=10),
        )

    def _make_invitation(self, **kwargs):
        defaults = {
            'tenant': self.tenant,
            'email': None,
            'phone': '13800000002',
            'role': 'member',
            'invited_by': self.owner,
            'expires_at': timezone.now() + timezone.timedelta(days=7),
        }
        defaults.update(kwargs)
        return Invitation.objects.create(**defaults)

    def _register(self, **overrides):
        payload = {
            'name': '李四',
            'phone': '13800000002',
            'code': '123456',
            'password': 'Passw0rd123',
            'tos_accepted': True,
            'invite_code': 'test-invite-code',
        }
        payload.update(overrides)
        return self.client.post('/api/auth/register/join/', payload, format='json')

    def test_join_registers_into_inviting_tenant_without_creating_a_new_one(self):
        self._make_code('13800000002')
        invitation = self._make_invitation(code='test-invite-code')

        response = self._register()

        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data['joined'])
        self.assertEqual(response.data['tenant_id'], self.tenant.id)
        self.assertEqual(response.data['tenant_name'], '示例科技有限公司')
        self.assertEqual(response.data['role'], 'member')

        # 没有新建租户 —— 加入的是邀请方那一个
        self.assertEqual(Tenant.objects.count(), 1)

        newcomer = User.objects.get(username='13800000002')
        membership = TeamMember.objects.get(tenant=self.tenant, user=newcomer)
        self.assertEqual(membership.role, 'member')
        self.assertEqual(membership.invited_by_id, self.owner.id)

        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'accepted')
        self.assertIsNotNone(invitation.accepted_at)

        # 发出来的 token 必须已经是这个公司的上下文
        claims = build_tenant_claims(newcomer)
        self.assertEqual(claims['tenant_id'], self.tenant.id)
        self.assertEqual(claims['roles'], ['member'])

    def test_join_works_with_the_invited_email_too(self):
        self._make_code('newcomer@example.com', by_phone=False)
        self._make_invitation(code='test-invite-code', email='newcomer@example.com', phone=None)

        payload = {
            'name': '李四',
            'email': 'newcomer@example.com',
            'code': '123456',
            'password': 'Passw0rd123',
            'tos_accepted': True,
            'invite_code': 'test-invite-code',
        }
        response = self.client.post('/api/auth/register/join/', payload, format='json')

        self.assertEqual(response.status_code, 201, response.data)
        newcomer = User.objects.get(username='newcomer@example.com')
        self.assertTrue(
            TeamMember.objects.filter(tenant=self.tenant, user=newcomer).exists()
        )

    def test_join_carries_invitation_product_permissions(self):
        self._make_code('13800000002')
        self._make_invitation(
            code='test-invite-code',
            product_permissions={'datacognis': {'access': True, 'role': 'admin'}},
        )

        response = self._register()

        self.assertEqual(response.status_code, 201, response.data)
        newcomer = User.objects.get(username='13800000002')
        membership = TeamMember.objects.get(tenant=self.tenant, user=newcomer)
        self.assertEqual(membership.product_permissions, {'datacognis': {'access': True, 'role': 'admin'}})

    def test_join_with_email_must_match_the_invitation(self):
        self._make_code('13800000002')
        self._make_invitation(code='test-invite-code', email='someone-else@example.com', phone=None)

        response = self._register()

        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(User.objects.filter(username='13800000002').exists())
        self.assertEqual(TeamMember.objects.count(), 1)

    def test_join_with_phone_must_match_the_invitation(self):
        self._make_code('13800000002')
        self._make_invitation(code='test-invite-code', phone='13900000009')

        response = self._register()

        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(User.objects.filter(username='13800000002').exists())

    def test_join_rejects_expired_invitation(self):
        self._make_code('13800000002')
        invitation = self._make_invitation(
            code='test-invite-code',
            expires_at=timezone.now() - timezone.timedelta(days=1),
        )

        response = self._register()

        self.assertEqual(response.status_code, 400, response.data)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'expired')

    def test_join_rejects_unknown_invite_code(self):
        self._make_code('13800000002')

        response = self._register()

        self.assertEqual(response.status_code, 404, response.data)
        self.assertFalse(User.objects.filter(username='13800000002').exists())

    def test_join_rejects_when_inviter_lost_management_rights(self):
        self._make_code('13800000002')
        self._make_invitation(code='test-invite-code')
        self.owner.team_memberships.filter(tenant=self.tenant).update(role='member')

        response = self._register()

        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(User.objects.filter(username='13800000002').exists())

    def test_join_rejects_already_accepted_invitation(self):
        self._make_code('13800000002')
        invitation = self._make_invitation(code='test-invite-code', status='accepted')

        response = self._register()

        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(User.objects.filter(username='13800000002').exists())
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'accepted')

    def test_join_rejects_existing_account(self):
        User.objects.create_user(
            username='13800000002', email='old@example.com', password='Passw0rd123',
        )
        self._make_code('13800000002')
        self._make_invitation(code='test-invite-code')

        response = self._register()

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('已注册', response.data['error'])
        self.assertEqual(TeamMember.objects.count(), 1)
