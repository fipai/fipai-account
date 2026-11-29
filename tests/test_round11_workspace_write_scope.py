"""第 11 轮回归测试：写路径与读路径都必须落在**当前工作空间**。

第 10 轮收窄了订阅读路径（当前订阅 / 订单 / /me/），
但**写路径**和**支付、发票两条业务线**还各写各的过滤条件 ——
读的时候按 A 公司算的钱，写的时候却能改到 B 公司的单子上。

这批用例盯的都是「该拦没拦」和「拦错了对象」：

1. 支付列表 / 退款列表 / 当前活跃订阅 —— 跨工作空间的行不该出现
2. 下单 / 申请退款 / 取消订阅 / 开通订阅 —— 跨工作空间的操作必须被拒
3. 开票 —— 票要开到**当前工作空间**的名下，订阅也不能跨公司挂

写路径比读路径更严：**定不下当前工作空间时**，
读端点退回「用户自己的数据」（不确定就先都给他），
写端点只允许操作「还没绑工作空间」的那笔 —— 写必须有明确落点。
"""
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from accounts.jwt import issue_token_pair
from invoices.models import InvoiceRequest
from payments.models import PaymentTransaction, RefundRequest
from subscriptions.models import Subscription, SubscriptionPlan
from teams.models import TeamMember
from tenants.models import Tenant
from tests.support import origin_client

User = get_user_model()


class FakeGateway:
    """是支付网关：下单成功，并给一个能付的链接。

    真实网关在测试环境里没有凭据 —— 用它替身，才能让「改前红」是确定性的，
    而不是「网关调用失败」凑出来的红。
    """

    def create_order(self, out_trade_no, amount, subject, notify_url, return_url=None):
        return {
            'code': 0,
            'message': 'success',
            'data': {
                'trade_no': f'TRADE-{out_trade_no}',
                'pay_url': f'https://pay.example/checkout/{out_trade_no}',
                'qr_code': f'https://pay.example/qr/{out_trade_no}',
            },
        }


def _unique(prefix: str) -> str:
    return f'{prefix}_{uuid.uuid4().hex[:12]}'


class TwoWorkspaceBase(TestCase):
    """一个人、两个工作空间、两笔各自付费的订阅。

    A 的套餐到期更晚 —— 旧实现按 ``-end_date`` 取第一条，
    于是永远返回 A 的那条，测试才有区分力。
    """

    def setUp(self):
        self.client = origin_client()

        self.plan_a = SubscriptionPlan.objects.create(
            product='agenticorcha', tier='basic', period='monthly',
            name='A 公司的 AgenticOrcha', price=Decimal('99.00'),
            max_users=10, is_active=True,
        )
        self.plan_b = SubscriptionPlan.objects.create(
            product='businessbuilder', tier='professional', period='monthly',
            name='B 公司的 BusinessBuilder', price=Decimal('198.00'),
            max_users=10, is_active=True,
        )

        self.user = self.make_user()
        self.tenant_a = self.make_tenant('A 公司', owner=self.user)
        self.tenant_b = self.make_tenant('B 公司', owner=self.user)
        self.make_member(self.tenant_a, self.user, role='owner')
        self.make_member(self.tenant_b, self.user, role='owner')

        self.sub_a = self.active_subscription(self.user, self.plan_a, self.tenant_a, days=365)
        self.sub_b = self.active_subscription(self.user, self.plan_b, self.tenant_b, days=30)

        self.pay_a = self.pay(self.sub_a)
        self.pay_b = self.pay(self.sub_b)

    # -- 构造工具 ------------------------------------------------------

    def make_user(self, username=None, email=None, password='Passw0rd123'):
        username = username or _unique('user')
        email = email or f'{username}@example.com'
        return User.objects.create_user(
            username=username, email=email, password=password,
        )

    def make_tenant(self, name, owner=None, status='active', type='enterprise'):
        return Tenant.objects.create(
            name=name, slug=_unique('tenant'), owner=owner,
            status=status, type=type, is_active=True,
        )

    def make_member(self, tenant, user, role='member'):
        return TeamMember.objects.create(
            tenant=tenant, user=user, role=role, status='active',
            product_permissions={},
        )

    def active_subscription(self, user, plan, tenant, days=30):
        return Subscription.objects.create(
            user=user, plan=plan, status='active', tenant=tenant,
            start_date=timezone.now(),
            end_date=timezone.now() + timezone.timedelta(days=days),
        )

    def pay(self, subscription, amount=None):
        return PaymentTransaction.objects.create(
            subscription=subscription,
            user=subscription.user,
            out_trade_no=_unique('trade'),
            amount=amount if amount is not None else subscription.plan.price,
            gateway='alipay',
            status='paid',
            subject=subscription.plan.name,
        )

    def auth(self, user, tenant_id=None):
        access, _ = issue_token_pair(user, tenant_id=tenant_id)
        return {'HTTP_AUTHORIZATION': f'Bearer {access}'}

    def auth_b(self):
        return self.auth(self.user, self.tenant_b.id)

    def auth_a(self):
        return self.auth(self.user, self.tenant_a.id)


class WorkspaceScopedListTests(TwoWorkspaceBase):
    """列表端点：跨工作空间的行不该混进来。"""

    def test_payment_list_only_shows_the_current_workspace(self):
        """交易号是支付网关侧的凭据 —— 跟订单号配对就能去网关侧查这笔单。

        以前只按 user 过滤，人在 B 公司时 A 公司的订单会混进列表里。
        """
        resp = self.client.get('/api/payments/', **self.auth_b())

        self.assertEqual(resp.status_code, 200)
        ids = {row['id'] for row in resp.data}
        self.assertIn(self.pay_b.id, ids)
        self.assertNotIn(self.pay_a.id, ids)

    def test_payment_list_follows_the_workspace_switch(self):
        resp = self.client.get('/api/payments/', **self.auth_a())

        self.assertEqual(resp.status_code, 200)
        ids = {row['id'] for row in resp.data}
        self.assertIn(self.pay_a.id, ids)
        self.assertNotIn(self.pay_b.id, ids)

    def test_refund_list_only_shows_the_current_workspace(self):
        """退款单上有金额、交易号，还有运营审批的备注。"""
        refund_a = RefundRequest.objects.create(
            user=self.user, transaction=self.pay_a, subscription=self.sub_a,
            amount=self.pay_a.amount, reason='A 公司的退款理由，够长了吗。',
            status='pending',
        )
        refund_b = RefundRequest.objects.create(
            user=self.user, transaction=self.pay_b, subscription=self.sub_b,
            amount=self.pay_b.amount, reason='B 公司的退款理由，够长了吗。',
            status='pending',
        )

        resp = self.client.get('/api/payments/refunds/', **self.auth_b())

        self.assertEqual(resp.status_code, 200)
        ids = {row['id'] for row in resp.data}
        self.assertIn(refund_b.id, ids)
        self.assertNotIn(refund_a.id, ids)

    def test_active_subscription_endpoint_only_shows_the_current_workspace(self):
        resp = self.client.get('/api/subscriptions/active/', **self.auth_b())

        self.assertEqual(resp.status_code, 200)
        ids = {row['id'] for row in resp.data}
        self.assertIn(self.sub_b.id, ids)
        self.assertNotIn(self.sub_a.id, ids)

    def test_unbound_payment_counts_as_the_current_workspace(self):
        """还没绑工作空间的那笔（付了钱没点「确认开通」）算当前工作空间的。"""
        unbound_plan = SubscriptionPlan.objects.create(
            product='decisionops', tier='basic', period='monthly',
            name='还没绑工作空间的套餐', price=Decimal('50.00'),
            max_users=5, is_active=True,
        )
        unbound = Subscription.objects.create(
            user=self.user, plan=unbound_plan, status='active', tenant=None,
            start_date=timezone.now(),
            end_date=timezone.now() + timezone.timedelta(days=10),
        )
        unbound_payment = self.pay(unbound)

        resp = self.client.get('/api/payments/', **self.auth_b())

        ids = {row['id'] for row in resp.data}
        self.assertIn(unbound_payment.id, ids)


class CrossWorkspaceWriteRejectedTests(TwoWorkspaceBase):
    """写路径：跨工作空间的操作必须被拒。"""

    def test_create_order_rejects_a_subscription_from_another_workspace(self):
        """人在 B 公司时能对 A 公司的订阅下单 —— A 公司账上就多一笔单子，
        金额按 A 的套餐算，付款二维码也真的发得出去。"""
        pending = Subscription.objects.create(
            user=self.user, plan=self.plan_a, status='pending', tenant=self.tenant_a,
        )

        with patch('payments.views.get_gateway', return_value=FakeGateway()):
            resp = self.client.post(
                '/api/payments/create_order',
                {'subscription_id': pending.id, 'gateway': 'alipay'},
                format='json',
                **self.auth_b(),
            )

        self.assertEqual(resp.status_code, 404)
        self.assertIn('工作空间', str(resp.data['error']))
        self.assertEqual(PaymentTransaction.objects.filter(subscription=pending).count(), 0)

    def test_refund_request_rejects_a_transaction_from_another_workspace(self):
        """退款是动钱的动作，落点必须跟当前上下文一致。

        以前只校验「是不是我自己的交易」—— 人在 B 公司可以对 A 公司的订单
        发起退款，运营收到的退款单指向的是 A 公司的订阅。
        """
        resp = self.client.post(
            '/api/payments/refunds/',
            {
                'transaction_id': self.pay_a.id,
                'reason': '这不是当前工作空间的订单，不该让我退款。',
            },
            format='json',
            **self.auth_b(),
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn('当前工作空间', str(resp.data['error']))
        self.assertEqual(RefundRequest.objects.count(), 0)

    def test_cancel_rejects_a_subscription_from_another_workspace(self):
        """取消后 A 公司全员的该产品权限立刻缩水 —— 是可用性破坏。"""
        resp = self.client.post(
            f'/api/subscriptions/{self.sub_a.id}/cancel/',
            format='json',
            **self.auth_b(),
        )

        self.assertEqual(resp.status_code, 404)
        self.assertIn('工作空间', str(resp.data['error']))
        self.sub_a.refresh_from_db()
        self.assertEqual(self.sub_a.status, 'active')

    def test_activate_rejects_a_subscription_from_another_workspace(self):
        """激活是绑定动作 —— 把 A 公司的订阅绑到 B 公司名下，
        产品权限就按 B 算了，A 公司付的钱落在 B 上。"""
        resp = self.client.post(
            f'/api/subscriptions/{self.sub_a.id}/activate/',
            {'company_email': 'owner@corp.example.com', 'tenant_name': 'B 公司'},
            format='json',
            **self.auth_b(),
        )

        self.assertEqual(resp.status_code, 404)
        self.sub_a.refresh_from_db()
        self.assertEqual(self.sub_a.tenant_id, self.tenant_a.id)

    def test_operations_are_allowed_on_the_current_workspace(self):
        """对照组：同一套代码在当前工作空间内必须照常工作。"""
        resp = self.client.post(
            f'/api/subscriptions/{self.sub_b.id}/cancel/',
            format='json',
            **self.auth_b(),
        )

        self.assertEqual(resp.status_code, 200)
        self.sub_b.refresh_from_db()
        self.assertEqual(self.sub_b.status, 'cancelled')

    def test_refund_request_is_allowed_on_the_current_workspace(self):
        resp = self.client.post(
            '/api/payments/refunds/',
            {
                'transaction_id': self.pay_b.id,
                'reason': '这是当前工作空间的订单，退款理由够长了。',
            },
            format='json',
            **self.auth_b(),
        )

        self.assertEqual(resp.status_code, 201)
        self.assertEqual(RefundRequest.objects.count(), 1)


class UndeterminedWorkspaceWriteTests(TwoWorkspaceBase):
    """定不下当前工作空间时，写路径比读路径更严。

    读：退回不收窄（用户自己的数据，不确定就先都给他）。
    写：只允许操作「还没绑工作空间」的那笔 —— 宁可少给一个操作，
    也不该在定不下落点的时候改到某个别的公司头上。
    """

    def setUp(self):
        super().setUp()
        # 一个没有任何成员关系的人：他名下却有一笔绑在 A 公司的订阅
        self.loner = self.make_user()
        self.loner_sub = Subscription.objects.create(
            user=self.loner, plan=self.plan_a, status='active', tenant=self.tenant_a,
            start_date=timezone.now(),
            end_date=timezone.now() + timezone.timedelta(days=30),
        )

    def test_cancel_is_rejected_when_the_workspace_cannot_be_determined(self):
        resp = self.client.post(
            f'/api/subscriptions/{self.loner_sub.id}/cancel/',
            format='json',
            **self.auth(self.loner),
        )

        self.assertEqual(resp.status_code, 404)
        self.loner_sub.refresh_from_db()
        self.assertEqual(self.loner_sub.status, 'active')

    def test_unbound_subscription_is_still_operable(self):
        """还没绑工作空间的那笔 —— 付了钱没点「确认开通」，正是要操作的那笔。"""
        unbound = Subscription.objects.create(
            user=self.loner, plan=self.plan_a, status='pending', tenant=None,
        )
        self.pay(unbound)  # 开通的前提是这笔已经付过钱

        resp = self.client.post(
            f'/api/subscriptions/{unbound.id}/activate/',
            {'company_email': 'owner@corp.example.com', 'tenant_name': '新公司'},
            format='json',
            **self.auth(self.loner),
        )

        self.assertEqual(resp.status_code, 200)
        unbound.refresh_from_db()
        self.assertIsNotNone(unbound.tenant_id)


class InvoiceWorkspaceTests(TwoWorkspaceBase):
    """开票：票要开到**当前工作空间**的名下，订阅也不能跨公司挂。

    发票里有公司抬头、税号、金额 —— 那是「这张票开给谁」，
    开错公司就是两家公司的账混在一张发票里。
    """

    def test_invoice_is_issued_to_the_current_workspace(self):
        resp = self.client.post(
            '/api/invoices/',
            {
                'invoice_type': 'normal',
                'title': 'B 公司的抬头',
                'tax_id': '91110000B',
                'subscription_id': self.sub_b.id,
            },
            format='json',
            **self.auth_b(),
        )

        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['tenant'], self.tenant_b.id)
        self.assertEqual(resp.data['tenant_name'], 'B 公司')
        self.assertEqual(str(resp.data['amount']), '198.00')

    def test_invoice_falls_back_to_the_earliest_owner_tenant_without_a_workspace(self):
        """令牌里没有租户上下文时，退回最早的一个 owner 租户（与原有行为一致）。"""
        resp = self.client.post(
            '/api/invoices/',
            {
                'invoice_type': 'normal',
                'title': '没有工作空间上下文时的抬头',
                'amount': '66.00',
            },
            format='json',
            **self.auth(self.user),
        )

        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['tenant'], self.tenant_a.id)

    def test_invoice_cannot_attach_a_subscription_from_another_workspace(self):
        """金额按别家公司的套餐算、票却开到这家公司名下 —— 两家的账混在一张发票里。"""
        resp = self.client.post(
            '/api/invoices/',
            {
                'invoice_type': 'normal',
                'title': 'B 公司的抬头',
                'subscription_id': self.sub_a.id,
            },
            format='json',
            **self.auth_b(),
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn('订阅', str(resp.data['error']))
        self.assertEqual(InvoiceRequest.objects.count(), 0)

    def test_invoice_requires_a_billing_tenant(self):
        """没有 owner 租户的人开不了票 —— 票必须有落点。"""
        loner = self.make_user()

        resp = self.client.post(
            '/api/invoices/',
            {
                'invoice_type': 'normal',
                'title': '没有公司的抬头',
                'amount': '66.00',
            },
            format='json',
            **self.auth(loner),
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn('租户', str(resp.data['error']))
