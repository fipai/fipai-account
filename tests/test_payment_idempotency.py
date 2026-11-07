"""重复下单、重复订阅、付了钱开不了租户。

同一个人、同一个产品，不该出现两个订单号，更不该被收两次钱。这三组用例
把这条链路上的每个「本来会多开一份」的地方都钉住：

1. **重复下单** —— 同一笔订阅在网关那边只开一笔订单，重复点「去支付」拿到
   的是同一张二维码，不是第二张能付的二维码。
2. **重复订阅** —— 连点两次「立即订阅」只有一笔待支付订阅。
3. **付了钱开不了租户** —— 支付成功会把订阅置为 active（那是「钱已收」的事实），
   租户是之后单独建的。开通端点只认 pending 的话，用户付完钱点「确认开通」
   会被 400 挡回去，永远开不出租户。
"""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from payments.models import PaymentTransaction
from subscriptions.models import Subscription, SubscriptionPlan
from tenants.models import Tenant

User = get_user_model()


class FakeGateway:
    """假装是支付网关：下单成功，并给一个能付的链接。"""

    def __init__(self):
        self.create_calls = []

    def create_order(self, out_trade_no, amount, subject, notify_url, return_url=None):
        self.create_calls.append(out_trade_no)
        return {
            'code': 0,
            'message': 'success',
            'data': {
                'trade_no': f'TRADE-{out_trade_no}',
                'pay_url': f'https://pay.example/checkout/{out_trade_no}',
                'qr_code': f'https://pay.example/qr/{out_trade_no}',
            },
        }


class PaymentIdempotencyTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='idem_user', email='idem@example.com', password='Passw0rd123'
        )
        self.plan = SubscriptionPlan.objects.create(
            product='agenticorcha', tier='pro', period='monthly',
            name='专业版', price='1499.00', max_users=50, max_api_calls=10000,
            is_active=True,
        )
        self.other_plan = SubscriptionPlan.objects.create(
            product='agenticorcha', tier='enterprise', period='monthly',
            name='企业版', price='4999.00', max_users=100, max_api_calls=50000,
            is_active=True,
        )
        self.client.force_authenticate(user=self.user)
        self.gateway = FakeGateway()

    def _pending_subscription(self, plan=None):
        return Subscription.objects.create(
            user=self.user, plan=plan or self.plan, status='pending'
        )

    def _create_order(self, subscription):
        return self.client.post(
            '/api/payments/create_order',
            {'subscription_id': subscription.pk, 'gateway': 'alipay'},
            format='json',
        )

    def test_repeated_order_creation_reuses_the_same_order(self):
        subscription = self._pending_subscription()

        with patch('payments.views.get_gateway', return_value=self.gateway):
            first = self._create_order(subscription)
            second = self._create_order(subscription)

        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(
            first.data['data']['out_trade_no'], second.data['data']['out_trade_no']
        )
        self.assertEqual(first.data['data']['pay_url'], second.data['data']['pay_url'])
        self.assertEqual(
            PaymentTransaction.objects.filter(subscription=subscription).count(), 1
        )
        # 网关只被叫了一次：第二次是复用，不是又开一笔。
        self.assertEqual(len(self.gateway.create_calls), 1)

    def test_order_without_pay_url_is_closed_before_a_new_one_is_opened(self):
        subscription = self._pending_subscription()
        stale = PaymentTransaction.objects.create(
            user=self.user, subscription=subscription, gateway='alipay',
            amount='1499.00', out_trade_no='STALE-ORDER-1', subject='专业版',
        )

        with patch('payments.views.get_gateway', return_value=self.gateway):
            response = self._create_order(subscription)

        self.assertEqual(response.status_code, 200, response.content)
        stale.refresh_from_db()
        self.assertEqual(stale.status, 'closed')
        self.assertEqual(
            PaymentTransaction.objects.filter(
                subscription=subscription, status='pending'
            ).count(),
            1,
        )

    def test_repeated_subscribe_reuses_the_same_pending_subscription(self):
        with patch('payments.views.get_gateway', return_value=self.gateway):
            first = self.client.post(
                '/api/subscriptions/', {'plan_id': self.plan.pk}, format='json'
            )
            second = self.client.post(
                '/api/subscriptions/', {'plan_id': self.plan.pk}, format='json'
            )

        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(first.data['id'], second.data['id'])
        self.assertEqual(
            Subscription.objects.filter(user=self.user, status='pending').count(), 1
        )

    def test_switching_plan_with_a_live_order_is_rejected(self):
        subscription = self._pending_subscription()
        PaymentTransaction.objects.create(
            user=self.user, subscription=subscription, gateway='alipay',
            amount='1499.00', out_trade_no='LIVE-ORDER-1', subject='专业版',
            pay_url='https://pay.example/checkout/LIVE-ORDER-1',
        )

        response = self.client.post(
            '/api/subscriptions/', {'plan_id': self.other_plan.pk}, format='json'
        )

        self.assertEqual(response.status_code, 400, response.content)
        subscription.refresh_from_db()
        self.assertEqual(subscription.plan_id, self.plan.pk)

    def test_switching_plan_without_a_live_order_keeps_one_subscription(self):
        subscription = self._pending_subscription()

        response = self.client.post(
            '/api/subscriptions/', {'plan_id': self.other_plan.pk}, format='json'
        )

        self.assertEqual(response.status_code, 200, response.content)
        subscription.refresh_from_db()
        self.assertEqual(subscription.plan_id, self.other_plan.pk)
        self.assertEqual(
            Subscription.objects.filter(user=self.user, status='pending').count(), 1
        )


class PaidSubscriptionActivationTests(TestCase):
    """付了钱就要能把租户开出来。"""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='paid_user', email='paid@example.com', password='Passw0rd123'
        )
        self.plan = SubscriptionPlan.objects.create(
            product='agenticorcha', tier='pro', period='monthly',
            name='专业版', price='1499.00', max_users=50, max_api_calls=10000,
            is_active=True,
        )
        self.client.force_authenticate(user=self.user)

    def _paid_subscription(self):
        subscription = Subscription.objects.create(
            user=self.user, plan=self.plan, status='pending'
        )
        payment = PaymentTransaction.objects.create(
            user=self.user, subscription=subscription, gateway='alipay',
            amount=Decimal('1499.00'), out_trade_no='PAID-ORDER-1', subject='专业版',
        )
        payment.mark_paid('TRADE-PAID-1')
        return subscription

    def _activate(self, subscription):
        return self.client.post(
            f'/api/subscriptions/{subscription.pk}/activate/',
            {'company_email': 'boss@example.com', 'tenant_name': '示例科技有限公司'},
            format='json',
        )

    def test_paid_subscription_is_active_and_still_needs_the_tenant(self):
        subscription = self._paid_subscription()
        subscription.refresh_from_db()
        # 支付成功就会把订阅置为 active —— 「钱已收」是事实。
        self.assertEqual(subscription.status, 'active')
        self.assertIsNone(subscription.tenant_id)

    def test_paid_subscription_can_open_the_tenant(self):
        subscription = self._paid_subscription()

        response = self._activate(subscription)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNotNone(response.data.get('tenant_id'))
        subscription.refresh_from_db()
        self.assertIsNotNone(subscription.tenant_id)
        self.assertEqual(Tenant.objects.filter(owner=self.user).count(), 1)

    def test_activating_twice_does_not_create_a_second_tenant(self):
        subscription = self._paid_subscription()

        first = self._activate(subscription)
        second = self._activate(subscription)

        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(first.data['tenant_id'], second.data['tenant_id'])
        self.assertEqual(Tenant.objects.filter(owner=self.user).count(), 1)

    def test_unpaid_subscription_still_cannot_open_a_tenant(self):
        subscription = Subscription.objects.create(
            user=self.user, plan=self.plan, status='pending'
        )

        response = self._activate(subscription)

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(Tenant.objects.filter(owner=self.user).count(), 0)


class TenantEnumerationTests(TestCase):
    """租户不能被匿名遍历。"""

    def test_public_tenant_endpoint_is_gone(self):
        owner = User.objects.create_user(username='pub_owner', password='Passw0rd123')
        tenant = Tenant.objects.create(
            name='示例科技有限公司', slug='public-probe-tenant', owner=owner,
            status='active', is_active=True,
        )

        response = APIClient().get(f'/api/tenants/{tenant.slug}/public/')

        self.assertEqual(response.status_code, 404)


class SeatUsageTests(TestCase):
    """席位口径：页面显示的已用必须和后端拦人的口径一致。"""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='seat_user', email='seat@example.com', password='Passw0rd123'
        )
        self.tenant = Tenant.objects.create(
            name='席位公司', slug='seat-tenant', owner=self.user,
            status='active', is_active=True, max_users=10, max_api_calls=1000,
        )
        self.client.force_authenticate(user=self.user)

    def test_seat_usage_counts_pending_invitations(self):
        from teams.models import Invitation, TeamMember

        TeamMember.objects.create(
            tenant=self.tenant, user=self.user, role='owner', status='active'
        )
        Invitation.objects.create(
            tenant=self.tenant, email='invitee@example.com', role='member',
            invited_by=self.user, status='pending', code='SEAT-CODE-1',
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )

        response = self.client.get(f'/api/tenants/{self.tenant.pk}/')

        self.assertEqual(response.status_code, 200, response.content)
        # 1 个在职成员 + 1 条待接受邀请
        self.assertEqual(response.data['seat_usage'], 2)
        self.assertEqual(response.data['seat_limit'], 10)
        self.assertEqual(response.data['member_count'], 1)

    def test_expired_invitation_does_not_hold_a_seat(self):
        from teams.models import Invitation, TeamMember

        TeamMember.objects.create(
            tenant=self.tenant, user=self.user, role='owner', status='active'
        )
        Invitation.objects.create(
            tenant=self.tenant, email='gone@example.com', role='member',
            invited_by=self.user, status='pending', code='SEAT-CODE-2',
            expires_at=timezone.now() - timezone.timedelta(days=1),
        )

        response = self.client.get(f'/api/tenants/{self.tenant.pk}/')

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data['seat_usage'], 1)
