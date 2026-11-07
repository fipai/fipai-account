"""席位与配额测试。

这条线上原来有两个洞：
1. Tenant.max_users 永远是模型默认的 5 —— 买了 100 席的公司实际只有 5 席；
2. 没有任何地方真正拦人 —— 席位只是个没人看的数字。

这里锁住两条契约：
- 买的席位要真的落到租户上（开通时同步，之后只升不降）；
- 席位满了要明说（加人/发邀请/接受邀请三条路都拦），且不破坏现有成员。
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from payments.models import PaymentTransaction
from subscriptions.models import Subscription, SubscriptionPlan
from teams.models import Invitation, TeamMember
from tenants.models import Tenant
from tenants.quota import SeatQuotaExceeded, assert_seat_available, sync_tenant_quota

User = get_user_model()


class SeatQuotaTestBase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.raise_request_exception = False
        self.owner = User.objects.create_user(
            username='seat_owner', email='seat_owner@example.com', password='Passw0rd123'
        )
        self.member = User.objects.create_user(
            username='seat_member', email='seat_member@example.com', password='Passw0rd123'
        )
        self.tenant = Tenant.objects.create(
            name='席位测试公司',
            slug='seat-quota-tenant',
            owner=self.owner,
            status='active',
            is_active=True,
            max_users=2,
            max_api_calls=10000,
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.owner, role='owner', status='active'
        )
        self.client.force_authenticate(user=self.owner)

    def make_plan(self, max_users=50, product='agenticorcha'):
        return SubscriptionPlan.objects.create(
            product=product,
            tier='enterprise',
            period='monthly',
            name=f'{product} 企业版',
            price='9999.00',
            max_users=max_users,
            max_api_calls=100000,
            max_storage_gb=100,
            is_active=True,
        )

    def make_paid_subscription(self, user, plan):
        subscription = Subscription.objects.create(
            user=user, plan=plan, status='pending'
        )
        PaymentTransaction.objects.create(
            subscription=subscription,
            user=user,
            out_trade_no=f'seat_trade_{subscription.id}',
            amount=plan.price,
            gateway='alipay',
            status='paid',
        )
        return subscription


class QuotaSyncTests(SeatQuotaTestBase):
    def test_activation_uses_plan_quota_not_model_default(self):
        """开通后租户席位应等于套餐席位，而不是模型默认的 5。"""
        plan = self.make_plan(max_users=50)
        subscription = self.make_paid_subscription(self.owner, plan)

        response = self.client.post(
            f'/api/subscriptions/{subscription.id}/activate/',
            {'company_email': 'seat_owner@example.com', 'tenant_name': '新公司'},
            format='json',
        )
        self.assertEqual(response.status_code, 200)

        tenant = Tenant.objects.get(pk=response.data['tenant_id'])
        self.assertEqual(tenant.max_users, 50)
        self.assertEqual(tenant.max_api_calls, 100000)

    def test_second_subscription_raises_existing_tenant_quota(self):
        """已有租户再买一个更大的套餐，租户配额要跟着抬。"""
        plan = self.make_plan(max_users=50)
        subscription = self.make_paid_subscription(self.owner, plan)

        response = self.client.post(
            f'/api/subscriptions/{subscription.id}/activate/',
            {'company_email': 'seat_owner@example.com', 'tenant_name': '原公司'},
            format='json',
        )
        self.assertEqual(response.status_code, 200)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.max_users, 50)

    def test_sync_never_drops_below_current_member_count(self):
        """老租户套餐只有 5 席却已经有 8 个人 —— 不能被人为卡死。"""
        for index in range(7):
            user = User.objects.create_user(
                username=f'seat_extra_{index}', email=f'seat_extra_{index}@example.com'
            )
            TeamMember.objects.create(
                tenant=self.tenant, user=user, role='member', status='active'
            )

        plan = self.make_plan(max_users=5)
        subscription = self.make_paid_subscription(self.owner, plan)
        subscription.tenant = self.tenant
        subscription.status = 'active'
        subscription.start_date = timezone.now()
        subscription.end_date = timezone.now() + timezone.timedelta(days=30)
        subscription.save()

        sync_tenant_quota(self.tenant)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.max_users, 8)

    def test_quota_does_not_drop_when_subscription_cancels(self):
        """取消订阅不该把已经在用的人卡住 —— 配额只升不降。"""
        plan = self.make_plan(max_users=50)
        subscription = self.make_paid_subscription(self.owner, plan)
        subscription.tenant = self.tenant
        subscription.status = 'active'
        subscription.start_date = timezone.now()
        subscription.end_date = timezone.now() + timezone.timedelta(days=30)
        subscription.save()

        sync_tenant_quota(self.tenant)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.max_users, 50)

        subscription.cancel()
        sync_tenant_quota(self.tenant)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.max_users, 50)


class SeatEnforcementTests(SeatQuotaTestBase):
    def test_direct_member_add_beyond_quota_is_rejected(self):
        """席位满了要明说，而且不能把人加进去。"""
        TeamMember.objects.create(
            tenant=self.tenant, user=self.member, role='member', status='active'
        )

        third = User.objects.create_user(
            username='seat_third', email='seat_third@example.com'
        )
        response = self.client.post(
            '/api/teams/members/',
            {'tenant_id': self.tenant.id, 'email': third.email, 'role': 'member'},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('席位已满', response.data['error'])
        self.assertFalse(
            TeamMember.objects.filter(tenant=self.tenant, user=third).exists()
        )

    def test_invite_beyond_quota_is_rejected(self):
        TeamMember.objects.create(
            tenant=self.tenant, user=self.member, role='member', status='active'
        )
        response = self.client.post(
            f'/api/tenants/{self.tenant.id}/invite/',
            {'email': 'seat_new@example.com', 'role': 'member'},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('席位已满', response.data['error'])
        self.assertEqual(Invitation.objects.filter(tenant=self.tenant).count(), 0)

    def test_pending_invitation_reserves_a_seat(self):
        """待接受的邀请也占席 —— 否则可以先发一堆邀请再超编。"""
        first = self.client.post(
            f'/api/tenants/{self.tenant.id}/invite/',
            {'email': 'seat_invitee_1@example.com', 'role': 'member'},
            format='json',
        )
        self.assertEqual(first.status_code, 201)

        second = self.client.post(
            f'/api/tenants/{self.tenant.id}/invite/',
            {'email': 'seat_invitee_2@example.com', 'role': 'member'},
            format='json',
        )
        self.assertEqual(second.status_code, 400)
        self.assertIn('席位已满', second.data['error'])

    def test_teams_invitation_endpoint_also_respects_quota(self):
        """两条邀请入口要守同一条规则。"""
        TeamMember.objects.create(
            tenant=self.tenant, user=self.member, role='member', status='active'
        )
        response = self.client.post(
            '/api/teams/invitations/',
            {
                'tenant_id': self.tenant.id,
                'email': 'seat_invitee_3@example.com',
                'role': 'member',
            },
            format='json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('席位已满', response.data['error'])

    def test_accepting_invitation_beyond_quota_is_rejected(self):
        """邀请发出后公司又加满了人 —— 不能硬把人塞进来。"""
        TeamMember.objects.create(
            tenant=self.tenant, user=self.member, role='member', status='active'
        )
        invitee = User.objects.create_user(
            username='seat_late', email='seat_late@example.com'
        )
        invitation = Invitation.objects.create(
            tenant=self.tenant,
            email='seat_late@example.com',
            role='member',
            invited_by=self.owner,
            code='seat-late-code',
            expires_at=timezone.now() + timezone.timedelta(days=7),
        )

        client = APIClient()
        client.force_authenticate(user=invitee)
        response = client.post(
            '/api/teams/invitations/accept/',
            {'code': invitation.code},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('席位已满', response.data['error'])
        self.assertFalse(
            TeamMember.objects.filter(tenant=self.tenant, user=invitee).exists()
        )

    def test_invitation_accepted_when_seat_is_available(self):
        """席位够的时候，正常流程不受影响。"""
        invitation = Invitation.objects.create(
            tenant=self.tenant,
            email='seat_member@example.com',
            role='member',
            invited_by=self.owner,
            code='seat-ok-code',
            expires_at=timezone.now() + timezone.timedelta(days=7),
        )

        client = APIClient()
        client.force_authenticate(user=self.member)
        response = client.post(
            '/api/teams/invitations/accept/',
            {'code': invitation.code},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            TeamMember.objects.filter(
                tenant=self.tenant, user=self.member, status='active'
            ).exists()
        )

    def test_assert_seat_available_raises_with_counts(self):
        TeamMember.objects.create(
            tenant=self.tenant, user=self.member, role='member', status='active'
        )
        with self.assertRaises(SeatQuotaExceeded) as ctx:
            assert_seat_available(self.tenant)
        self.assertEqual(ctx.exception.limit, 2)
        self.assertEqual(ctx.exception.used, 2)
        self.assertIn('2/2', ctx.exception.message)


class TenantSeatExposureTests(SeatQuotaTestBase):
    def test_tenant_detail_exposes_member_count(self):
        """席位要讲「已用 / 上限」—— 光给上限用户不知道还剩几个位置。"""
        TeamMember.objects.create(
            tenant=self.tenant, user=self.member, role='member', status='active'
        )
        response = self.client.get(f'/api/tenants/{self.tenant.id}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['member_count'], 2)
        self.assertEqual(response.data['max_users'], 2)
