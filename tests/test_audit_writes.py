"""审计写端测试。

之前 audit 只有读端 —— AuditLog.log() 只在测试里被调用，
生产 audit_log 表一行都没有。这里锁住「关键动作必须落审计」这条契约。

审计写入走 transaction.on_commit，所以断言要用 captureOnCommitCallbacks 包住
发起请求的那一次调用；否则 Django TestCase 的外层事务永不提交，回调不会执行。
"""
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from audit.models import AuditLog
from teams.models import Invitation, TeamMember
from tenants.models import Tenant

User = get_user_model()


class AuditWriteTestBase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.owner = User.objects.create_user(
            username='audit_owner', email='audit_owner@example.com', password='Passw0rd123'
        )
        self.member = User.objects.create_user(
            username='audit_member', email='audit_member@example.com', password='Passw0rd123'
        )
        self.tenant = Tenant.objects.create(
            name='Audit Tenant',
            slug='audit-tenant',
            domain='audit.example.com',
            owner=self.owner,
            status='active',
            is_active=True,
            current_plan='professional',
            max_users=25,
            max_api_calls=50000,
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.owner, role='owner', status='active'
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.member, role='member', status='active'
        )
        self.client.force_authenticate(user=self.owner)

    def actions(self):
        return list(
            AuditLog.objects.values_list('action', flat=True).order_by('created_at')
        )


class AccountLifecycleAuditTests(AuditWriteTestBase):
    def test_password_login_is_audited(self):
        client = APIClient()
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(
                '/api/auth/login/',
                {'username': 'audit_owner', 'password': 'Passw0rd123'},
                HTTP_ORIGIN='https://home.fipai.cn',
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn('login', self.actions())

    def test_logout_is_audited_and_names_the_user(self):
        from accounts.jwt import issue_token_pair

        _, refresh = issue_token_pair(self.owner)
        client = APIClient()
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post('/api/auth/logout/', {'refresh': refresh})
        self.assertEqual(response.status_code, 200)

        rows = AuditLog.objects.filter(action='logout')
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().user_id, self.owner.id)

    def test_logout_of_unknown_token_is_not_audited(self):
        """伪造 token 不能把「登出」记到别人账上。"""
        client = APIClient()
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post('/api/auth/logout/', {'refresh': 'not-a-real-token'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AuditLog.objects.filter(action='logout').count(), 0)

    def test_password_change_is_audited(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                '/api/auth/password/',
                {'old_password': 'Passw0rd123', 'new_password': 'NewPassw0rd456'},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn('password_change', self.actions())

    def test_profile_update_is_audited_with_changed_fields(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch('/api/auth/profile/', {'first_name': '新名字'})
        self.assertEqual(response.status_code, 200)

        row = AuditLog.objects.filter(action='profile_update').first()
        self.assertIsNotNone(row)
        self.assertEqual(row.details['fields'], ['first_name'])

    def test_account_deletion_is_audited_without_pii(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete('/api/account/', {'password': 'Passw0rd123'})
        self.assertEqual(response.status_code, 200)

        row = AuditLog.objects.filter(action='account_deletion').first()
        self.assertIsNotNone(row)
        # 注销的意义就是把 PII 清掉，审计里不能再留一份邮箱
        self.assertNotIn('audit_owner@example.com', str(row.details))


class TeamAuditTests(AuditWriteTestBase):
    def test_direct_member_add_is_audited(self):
        newcomer = User.objects.create_user(
            username='audit_newcomer', email='audit_newcomer@example.com', password='Passw0rd123'
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                '/api/teams/members/',
                {'tenant_id': self.tenant.id, 'email': newcomer.email, 'role': 'member'},
            )
        self.assertEqual(response.status_code, 201)

        row = AuditLog.objects.filter(action='team_invite').first()
        self.assertIsNotNone(row)
        self.assertEqual(row.tenant_id, self.tenant.id)
        self.assertEqual(row.details['added_user_id'], newcomer.id)
        self.assertEqual(row.details['via'], 'direct_add')

    def test_member_removal_is_audited(self):
        membership = TeamMember.objects.get(user=self.member)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f'/api/teams/members/{membership.id}/remove/')
        self.assertEqual(response.status_code, 200)

        row = AuditLog.objects.filter(action='team_remove').first()
        self.assertIsNotNone(row)
        self.assertEqual(row.details['removed_user_id'], self.member.id)
        self.assertEqual(row.tenant_id, self.tenant.id)

    def test_invitation_accept_is_audited(self):
        invitation = Invitation.objects.create(
            tenant=self.tenant,
            email=self.member.email,
            role='member',
            invited_by=self.owner,
            code='audit-accept-code',
            expires_at=timezone.now() + timezone.timedelta(days=7),
        )
        # 让被邀请者重新走一次接受流程：先删掉已有成员关系
        TeamMember.objects.filter(user=self.member, tenant=self.tenant).delete()

        client = APIClient()
        client.force_authenticate(user=self.member)
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post('/api/teams/invitations/accept/', {'code': invitation.code})
        self.assertEqual(response.status_code, 200)

        row = AuditLog.objects.filter(action='team_accept').first()
        self.assertIsNotNone(row)
        self.assertEqual(row.tenant_id, self.tenant.id)
        self.assertEqual(row.user_id, self.member.id)


class AuditWriteRobustnessTests(TestCase):
    """审计写入本身不能影响业务结果。"""

    def setUp(self):
        self.user = User.objects.create_user(
            username='robust_user', email='robust@example.com', password='Passw0rd123'
        )

    def test_rolled_back_operation_leaves_no_audit_row(self):
        """回滚的操作不能留下「已成功」的假证据。"""
        from audit.utils import record

        class _Boom(Exception):
            pass

        with self.assertRaises(_Boom):
            with transaction.atomic():
                record('team_invite', user=self.user, details={'x': 1})
                raise _Boom()

        self.assertEqual(AuditLog.objects.filter(action='team_invite').count(), 0)

    def test_committed_operation_is_recorded(self):
        from audit.utils import record

        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                record('team_invite', user=self.user, details={'x': 1})

        self.assertEqual(AuditLog.objects.filter(action='team_invite').count(), 1)

    def test_unserializable_details_do_not_break_the_write(self):
        from audit.utils import record

        with self.captureOnCommitCallbacks(execute=True):
            record('team_invite', user=self.user, details={'bad': object()})

        row = AuditLog.objects.filter(action='team_invite').first()
        self.assertIsNotNone(row)
        self.assertIn('unserializable', row.details)

    def test_audit_failure_does_not_break_the_business_call(self):
        """审计写失败只能记日志，不能把业务请求带崩。"""
        from audit.utils import record

        with mock.patch(
            'audit.models.AuditLog.log', side_effect=RuntimeError('audit down')
        ):
            with self.captureOnCommitCallbacks(execute=True):
                record('team_invite', user=self.user)

        self.assertEqual(AuditLog.objects.filter(action='team_invite').count(), 0)
