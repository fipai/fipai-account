"""写路由保护与成员回归测试。

这两组问题都是「接口看起来能改，实际上不该让你改」：

1. **通用写路由开着，序列化器没标只读的字段直接可写** ——
   发票金额、订阅挂的租户、支付金额、退款金额都能被普通登录用户改。
   发票金额改小是实打实的资损；订阅的 tenant 改指向别的租户，
   等于把别人的产品权限挂到自己名下，或者把对方的订阅摘走。

2. **移除成员走软删除，被移除的人就再也回不来了** ——
   unique_together(tenant, user) 还在，行也还在（status='disabled'），
   于是「已是成员」的判断永远成立，加人、邀请、接受邀请三条路全被堵死。
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from invoices.models import InvoiceRequest
from payments.models import PaymentTransaction, RefundRequest
from subscriptions.models import Subscription, SubscriptionPlan
from teams.models import Invitation, TeamMember
from tenants.models import Tenant

User = get_user_model()


class WriteProtectedViewSetTests(TestCase):
    """通用写路由必须关掉。"""

    def setUp(self):
        self.client = APIClient()
        self.client.raise_request_exception = False
        self.user = User.objects.create_user(
            username='wp_user', email='wp_user@example.com', password='Passw0rd123'
        )
        self.tenant = Tenant.objects.create(
            name='写保护公司', slug='write-protected-tenant', owner=self.user,
            status='active', is_active=True, max_users=10, max_api_calls=1000,
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.user, role='owner', status='active'
        )
        self.plan = SubscriptionPlan.objects.create(
            product='agenticorcha', tier='enterprise', period='monthly',
            name='企业版', price='9999.00', max_users=100, max_api_calls=100000,
            max_storage_gb=100, is_active=True,
        )
        self.client.force_authenticate(user=self.user)

    def test_invoice_amount_cannot_be_rewritten(self):
        invoice = InvoiceRequest.objects.create(
            user=self.user, tenant=self.tenant, invoice_type='normal',
            title='示例科技有限公司', amount='999.00', status='pending',
        )
        for method in ('put', 'patch'):
            response = getattr(self.client, method)(
                f'/api/invoices/{invoice.pk}',
                {'amount': '0.01'}, format='json',
            )
            self.assertEqual(response.status_code, 405, method)
        invoice.refresh_from_db()
        self.assertEqual(str(invoice.amount), '999.00')

    def test_subscription_tenant_cannot_be_repointed(self):
        other_tenant = Tenant.objects.create(
            name='别人的公司', slug='other-tenant', owner=self.user,
            status='active', is_active=True, max_users=10, max_api_calls=1000,
        )
        subscription = Subscription.objects.create(
            user=self.user, plan=self.plan, status='pending', tenant=self.tenant,
        )
        response = self.client.patch(
            f'/api/subscriptions/{subscription.pk}/',
            {'tenant': other_tenant.pk}, format='json',
        )
        self.assertEqual(response.status_code, 405)
        subscription.refresh_from_db()
        self.assertEqual(subscription.tenant_id, self.tenant.pk)

    def test_payment_amount_and_paid_at_cannot_be_rewritten(self):
        subscription = Subscription.objects.create(
            user=self.user, plan=self.plan, status='pending', tenant=self.tenant,
        )
        payment = PaymentTransaction.objects.create(
            user=self.user, subscription=subscription, gateway='alipay',
            amount='999.00', out_trade_no='FIPWP0001', subject='测试订单',
        )
        response = self.client.patch(
            f'/api/payments/{payment.pk}',
            {'amount': '0.01', 'paid_at': timezone.now().isoformat()}, format='json',
        )
        self.assertEqual(response.status_code, 405)
        payment.refresh_from_db()
        self.assertEqual(str(payment.amount), '999.00')
        self.assertIsNone(payment.paid_at)

    def test_refund_amount_cannot_be_rewritten(self):
        subscription = Subscription.objects.create(
            user=self.user, plan=self.plan, status='pending', tenant=self.tenant,
        )
        payment = PaymentTransaction.objects.create(
            user=self.user, subscription=subscription, gateway='alipay',
            amount='999.00', out_trade_no='FIPWP0002', subject='测试订单',
        )
        refund = RefundRequest.objects.create(
            user=self.user, transaction=payment, subscription=subscription,
            amount='999.00', reason='不想要了', status='pending',
        )
        response = self.client.patch(
            f'/api/payments/refunds/{refund.pk}/',
            {'amount': '9999.00'}, format='json',
        )
        self.assertEqual(response.status_code, 405)
        refund.refresh_from_db()
        self.assertEqual(str(refund.amount), '999.00')


class RemovedMemberCanReturnTests(TestCase):
    """被移除的成员要能重新加入 —— 软删除不该把人永久挡在门外。"""

    def setUp(self):
        self.client = APIClient()
        self.client.raise_request_exception = False
        self.owner = User.objects.create_user(
            username='rm_owner', email='rm_owner@example.com', password='Passw0rd123'
        )
        self.former = User.objects.create_user(
            username='rm_former', email='rm_former@example.com', password='Passw0rd123'
        )
        self.tenant = Tenant.objects.create(
            name='回归公司', slug='removed-member-tenant', owner=self.owner,
            status='active', is_active=True, max_users=10, max_api_calls=1000,
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.owner, role='owner', status='active'
        )
        self.membership = TeamMember.objects.create(
            tenant=self.tenant, user=self.former, role='member', status='active',
        )
        self.client.force_authenticate(user=self.owner)

    def _remove_member(self):
        response = self.client.post(f'/api/teams/members/{self.membership.pk}/remove/')
        self.assertEqual(response.status_code, 200)
        self.membership.refresh_from_db()
        self.assertEqual(self.membership.status, 'disabled')

    def test_removed_member_can_be_added_again(self):
        self._remove_member()
        response = self.client.post(
            '/api/teams/members/',
            {'tenant_id': self.tenant.pk, 'email': self.former.email, 'role': 'member'},
            format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        membership = TeamMember.objects.get(tenant=self.tenant, user=self.former)
        self.assertEqual(membership.status, 'active')
        self.assertEqual(TeamMember.objects.filter(tenant=self.tenant, user=self.former).count(), 1)

    def test_removed_member_can_be_invited_again(self):
        self._remove_member()
        response = self.client.post(
            '/api/teams/invitations/',
            {'tenant_id': self.tenant.pk, 'email': self.former.email, 'role': 'member'},
            format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(
            Invitation.objects.filter(
                tenant=self.tenant, email=self.former.email, status='pending'
            ).exists()
        )

    def test_removed_member_can_accept_invitation_again(self):
        self._remove_member()
        invitation = Invitation.objects.create(
            tenant=self.tenant, email=self.former.email, role='member',
            invited_by=self.owner, code='reactivate-token-001',
            expires_at=timezone.now() + timezone.timedelta(days=7),
        )
        client = APIClient()
        client.raise_request_exception = False
        client.force_authenticate(user=self.former)
        response = client.post(
            '/api/teams/invitations/accept/',
            {'code': invitation.code}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        membership = TeamMember.objects.get(tenant=self.tenant, user=self.former)
        self.assertEqual(membership.status, 'active')
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'accepted')

    def test_member_list_hides_removed_members(self):
        self._remove_member()
        response = self.client.get('/api/teams/members/')
        self.assertEqual(response.status_code, 200)
        member_ids = [row['id'] for row in response.data]
        self.assertNotIn(self.membership.pk, member_ids)

    def test_removed_member_cannot_change_own_role(self):
        self._remove_member()
        response = self.client.put(
            f'/api/teams/members/{self.membership.pk}/update_role/',
            {'role': 'admin'}, format='json',
        )
        self.assertEqual(response.status_code, 404)
