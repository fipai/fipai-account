"""成员的产品权限：口径、界面数据、变更审计。

这条主线之前是**管不住的**：

- 门户的邀请流程从来不传 product_permissions → 被邀请的人一接受就拿到公司全部产品；
- 门户没有按成员分配产品权限的界面（TeamManagement 里完全没有这个概念）；
- ``TeamMember.has_product_access()`` 对 ``{}`` 返回 False，与真实语义正好相反
  （``{}`` = 继承公司全部产品），全项目却无人调用它；
- 成员列表只给原始 map，不给「这个人实际能用哪些产品」，
  管理员只能自己猜。

现在锁住三条契约：

1. 权限判定只有一处（``fipai.products.resolve_product_access``），
   签 JWT 的 product_scopes 与界面显示的 accessible_products 必须一致；
2. 管理员能把某个成员的产品权限改成「只给某几个」乃至「一个都不给」；
3. 改权限是授权变更，必须落审计。
"""
import datetime
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.jwt import get_membership_product_scopes
from audit.models import AuditLog
from fipai.products import (
    PRODUCT_KEYS,
    inherits_all_products,
    normalize_product_permissions,
    resolve_product_access,
)
from subscriptions.models import Subscription, SubscriptionPlan
from teams.models import TeamMember
from tenants.models import Tenant

User = get_user_model()


class ResolveProductAccessTests(TestCase):
    """口径本身。"""

    def test_empty_permissions_inherits_every_subscribed_product(self):
        self.assertEqual(
            resolve_product_access(['datacognis', 'decisionops'], {}),
            ['datacognis', 'decisionops'],
        )

    def test_non_dict_permissions_also_inherits(self):
        self.assertEqual(resolve_product_access(['datacognis'], None), ['datacognis'])
        self.assertEqual(resolve_product_access(['datacognis'], 'nonsense'), ['datacognis'])

    def test_non_empty_permissions_is_a_strict_allow_list(self):
        permissions = {'datacognis': {'access': True}}
        self.assertEqual(
            resolve_product_access(['datacognis', 'decisionops'], permissions),
            ['datacognis'],
        )

    def test_deny_entry_does_not_grant_anything_else(self):
        # 「只写了一个 false」= 什么都不给（不是「其余都继承」）。
        permissions = {'datacognis': {'access': False}}
        self.assertEqual(
            resolve_product_access(['datacognis', 'decisionops'], permissions),
            [],
        )

    def test_all_false_is_expressing_no_access_at_all(self):
        permissions = {key: {'access': False} for key in PRODUCT_KEYS}
        self.assertEqual(
            resolve_product_access(list(PRODUCT_KEYS), permissions),
            [],
        )

    def test_permission_cannot_grant_a_product_the_company_does_not_subscribe(self):
        permissions = {'decisionops': {'access': True}}
        self.assertEqual(resolve_product_access(['datacognis'], permissions), [])

    def test_product_keys_match_subscription_plan_choices(self):
        from subscriptions.models import SubscriptionPlan as Plan

        self.assertEqual(
            set(PRODUCT_KEYS),
            {choice[0] for choice in Plan.PRODUCT_CHOICES},
        )

    def test_inherits_all_products_helper(self):
        self.assertTrue(inherits_all_products({}))
        self.assertTrue(inherits_all_products(None))
        self.assertFalse(inherits_all_products({'datacognis': {'access': False}}))


class NormalizeProductPermissionsTests(TestCase):
    """写库前的校验 —— 拼错产品键不该静默变成「什么都不给」。"""

    def test_accepts_well_formed_map(self):
        normalized, error = normalize_product_permissions(
            {'datacognis': {'access': True}, 'decisionops': {'access': False}}
        )
        self.assertIsNone(error)
        self.assertEqual(
            normalized,
            {'datacognis': {'access': True}, 'decisionops': {'access': False}},
        )

    def test_rejects_unknown_product(self):
        normalized, error = normalize_product_permissions({'datacognis_typo': {'access': True}})
        self.assertIsNone(normalized)
        self.assertIn('未知产品', error)

    def test_rejects_non_bool_access(self):
        normalized, error = normalize_product_permissions({'datacognis': {'access': 'yes'}})
        self.assertIsNone(normalized)
        self.assertIn('access', error)

    def test_rejects_non_dict_value(self):
        normalized, error = normalize_product_permissions({'datacognis': True})
        self.assertIsNone(normalized)
        self.assertIn('对象', error)


class MemberProductPermissionApiTests(TestCase):
    """成员列表与改权限的接口。"""

    def setUp(self):
        self.client = APIClient()
        self.owner = User.objects.create_user(
            username='perm_owner', email='perm_owner@example.com', password='Passw0rd123'
        )
        self.member = User.objects.create_user(
            username='perm_member', email='perm_member@example.com', password='Passw0rd123'
        )
        self.tenant = Tenant.objects.create(
            name='Permission Tenant',
            slug='permission-tenant',
            owner=self.owner,
            status='active',
            is_active=True,
        )
        self.owner_membership = TeamMember.objects.create(
            tenant=self.tenant, user=self.owner, role='owner', status='active'
        )
        self.member_membership = TeamMember.objects.create(
            tenant=self.tenant, user=self.member, role='member', status='active'
        )
        for product in ('datacognis', 'decisionops'):
            plan = SubscriptionPlan.objects.create(
                product=product,
                tier='professional',
                period='monthly',
                name=f'{product} 专业版',
                price='99.00',
            )
            Subscription.objects.create(
                user=self.owner,
                plan=plan,
                tenant=self.tenant,
                status='active',
                start_date=timezone.now(),
                end_date=timezone.now() + datetime.timedelta(days=30),
            )
        self.client.force_authenticate(user=self.owner)

    def _members_payload(self):
        response = self.client.get(f'/api/tenants/{self.tenant.id}/members/')
        self.assertEqual(response.status_code, 200)
        return {item['user_id']: item for item in response.data}

    def test_members_endpoint_reports_effective_access(self):
        payload = self._members_payload()
        # 空 map = 继承公司全部产品
        self.assertEqual(
            payload[self.member.id]['accessible_products'],
            ['datacognis', 'decisionops'],
        )
        self.assertTrue(payload[self.member.id]['inherits_products'])

        self.member_membership.product_permissions = {'datacognis': {'access': True}}
        self.member_membership.save(update_fields=['product_permissions'])

        payload = self._members_payload()
        self.assertEqual(
            payload[self.member.id]['accessible_products'],
            ['datacognis'],
        )
        self.assertFalse(payload[self.member.id]['inherits_products'])

    def test_members_endpoint_matches_what_the_token_grants(self):
        """界面显示的「能用的产品」必须等于令牌里真正给的 scope。"""
        self.member_membership.product_permissions = {'decisionops': {'access': True}}
        self.member_membership.save(update_fields=['product_permissions'])

        payload = self._members_payload()
        self.assertEqual(
            payload[self.member.id]['accessible_products'],
            get_membership_product_scopes(self.member_membership),
        )

    def test_update_permissions_narrows_access(self):
        response = self.client.put(
            f'/api/teams/members/{self.member_membership.id}/update_permissions/',
            {'product_permissions': {'datacognis': {'access': True}}},
            format='json',
        )
        self.assertEqual(response.status_code, 200)

        self.member_membership.refresh_from_db()
        self.assertEqual(
            self.member_membership.product_permissions,
            {'datacognis': {'access': True}},
        )
        self.assertEqual(
            get_membership_product_scopes(self.member_membership),
            ['datacognis'],
        )

    def test_update_permissions_can_take_everything_away(self):
        permissions = {key: {'access': False} for key in PRODUCT_KEYS}
        response = self.client.put(
            f'/api/teams/members/{self.member_membership.id}/update_permissions/',
            {'product_permissions': permissions},
            format='json',
        )
        self.assertEqual(response.status_code, 200)

        self.member_membership.refresh_from_db()
        self.assertEqual(get_membership_product_scopes(self.member_membership), [])

    def test_update_permissions_rejects_unknown_product(self):
        response = self.client.put(
            f'/api/teams/members/{self.member_membership.id}/update_permissions/',
            {'product_permissions': {'datacognis_typo': {'access': True}}},
            format='json',
        )
        self.assertEqual(response.status_code, 400)
        self.member_membership.refresh_from_db()
        self.assertEqual(self.member_membership.product_permissions, {})

    def test_update_permissions_is_audited(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.put(
                f'/api/teams/members/{self.member_membership.id}/update_permissions/',
                {'product_permissions': {'datacognis': {'access': True}}},
                format='json',
            )
        self.assertEqual(response.status_code, 200)

        row = AuditLog.objects.filter(action='team_update_permissions').first()
        self.assertIsNotNone(row)
        self.assertEqual(row.tenant_id, self.tenant.id)
        self.assertEqual(row.resource_type, 'TeamMember')
        self.assertEqual(row.details['target_user_id'], self.member.id)
        self.assertEqual(row.details['before'], {})
        self.assertEqual(row.details['after'], {'datacognis': {'access': True}})

    def test_tenant_invite_carries_product_permissions(self):
        from teams.models import Invitation

        response = self.client.post(
            f'/api/tenants/{self.tenant.id}/invite/',
            {
                'email': 'invitee@example.com',
                'role': 'member',
                'product_permissions': {'datacognis': {'access': True}},
            },
            format='json',
        )
        self.assertEqual(response.status_code, 201)

        record = Invitation.objects.get(email='invitee@example.com')
        self.assertEqual(record.product_permissions, {'datacognis': {'access': True}})

    def test_tenant_invite_rejects_unknown_product(self):
        response = self.client.post(
            f'/api/tenants/{self.tenant.id}/invite/',
            {
                'email': 'bad@example.com',
                'role': 'member',
                'product_permissions': {'nope': {'access': True}},
            },
            format='json',
        )
        self.assertEqual(response.status_code, 400)


class PlatformGrantKeepsExistingAccessTests(TestCase):
    """平台授权命令不能顺带削掉别人原有的权限。"""

    def setUp(self):
        self.owner = User.objects.create_user(
            username='grant_owner', email='grant_owner@example.com'
        )
        self.tenant = Tenant.objects.create(
            name='Grant Tenant', slug='grant-tenant', owner=self.owner, status='active', is_active=True
        )
        self.member = TeamMember.objects.create(
            tenant=self.tenant, user=self.owner, role='owner', status='active'
        )
        plan = SubscriptionPlan.objects.create(
            product='agenticorcha',
            tier='enterprise',
            period='yearly',
            name='AgenticOrcha 企业版',
            price=0,
        )
        Subscription.objects.create(
            user=self.owner,
            plan=plan,
            tenant=self.tenant,
            status='active',
            start_date=timezone.now(),
            end_date=timezone.now() + datetime.timedelta(days=3650),
        )

    def test_granting_platform_products_keeps_inherited_access(self):
        # 授权前：product_permissions 为空 = 继承公司全部产品（这里只有 agenticorcha）。
        self.assertEqual(get_membership_product_scopes(self.member), ['agenticorcha'])

        call_command('grant_platform_products', '--tenant-id', str(self.tenant.id), stdout=StringIO())

        self.member.refresh_from_db()
        scopes = get_membership_product_scopes(self.member)
        # 三个平台产品是新加的，agenticorcha 是**原来就有**的，不能被收走。
        for product in ('datacognis', 'decisionops', 'businessbuilder', 'agenticorcha'):
            self.assertIn(product, scopes)


class DeadPermissionHelpersRemovedTests(TestCase):
    """那两个方法跟真实语义相反，且无人调用 —— 别让后来的人照着它写。"""

    def test_model_has_no_product_access_helper(self):
        self.assertFalse(hasattr(TeamMember, 'has_product_access'))
        self.assertFalse(hasattr(TeamMember, 'set_product_permission'))
