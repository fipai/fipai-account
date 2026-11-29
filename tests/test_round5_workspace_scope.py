"""第 5 轮回归测试。

这批用例盯的都是「接口返回 200，但数据给错了人」或者「该拦没拦」的问题：
读代码看不出来 —— 必须真跑起来断言。

覆盖：
1. 订阅开通该绑到哪个工作空间（死租户、当前租户、跨工作空间重复下单）
2. 发票与审计的可见性（普通成员不该看到全公司的钱和别人的 IP）
3. 注销账号时工作空间所有权的移交
4. 邮箱/手机号重复注册（以前是 500，或者注册成功却永远登不进去）
5. 过期订阅不该被报成「活跃」
6. 读出来的订阅/订单必须属于**当前工作空间**（第 10 轮补）
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from accounts.jwt import issue_token_pair
from accounts.models import AccountProfile, SMSCode
from audit.models import AuditLog
from invoices.models import InvoiceRequest
from payments.models import PaymentTransaction
from subscriptions.models import Subscription, SubscriptionPlan
from teams.models import TeamMember
from tenants.models import Tenant
from tests.support import origin_client

User = get_user_model()


def _unique(prefix: str) -> str:
    return f'{prefix}_{uuid.uuid4().hex[:12]}'


class WorkspaceTestBase(TestCase):
    def setUp(self):
        self.client = origin_client()
        self.plan = SubscriptionPlan.objects.create(
            product='datacognis',
            tier='professional',
            period='monthly',
            name='DataCognis 专业版',
            price=Decimal('99.00'),
            max_users=10,
            is_active=True,
        )

    def make_user(self, username=None, email=None, password='Passw0rd123'):
        username = username or _unique('user')
        email = email or f'{username}@example.com'
        return User.objects.create_user(
            username=username, email=email, password=password,
        )

    def make_tenant(self, name, owner=None, status='active', type='enterprise'):
        return Tenant.objects.create(
            name=name,
            slug=_unique('tenant'),
            owner=owner,
            status=status,
            type=type,
            is_active=True,
        )

    def make_member(self, tenant, user, role='member'):
        return TeamMember.objects.create(
            tenant=tenant,
            user=user,
            role=role,
            status='active',
            product_permissions={},
        )

    def paid_subscription(self, user, plan=None, tenant=None):
        """一笔已经付过钱的订阅（还没有租户绑定）。"""
        plan = plan or self.plan
        subscription = Subscription.objects.create(
            user=user, plan=plan, status='pending', tenant=tenant,
        )
        PaymentTransaction.objects.create(
            subscription=subscription,
            user=user,
            out_trade_no=_unique('trade'),
            amount=plan.price,
            gateway='alipay',
            status='paid',
            subject=plan.name,
        )
        return subscription

    def auth(self, user, tenant_id=None):
        access, _ = issue_token_pair(user, tenant_id=tenant_id)
        return {'HTTP_AUTHORIZATION': f'Bearer {access}'}


class SubscriptionWorkspaceBindingTests(WorkspaceTestBase):
    """订阅开通该绑到哪个工作空间。"""

    def test_activate_creates_new_tenant_when_the_previous_one_is_suspended(self):
        """租户被暂停后不能把订阅绑上去。

        死租户里成员关系还是 active 的，绑上去以后签出来的 JWT 是
        tenant_id=None、product_scopes=[] —— 用户付了钱却一个产品都进不去。
        """
        user = self.make_user()
        dead = self.make_tenant('已暂停的公司', owner=user, status='suspended')
        self.make_member(dead, user, role='owner')
        subscription = self.paid_subscription(user)

        resp = self.client.post(
            f'/api/subscriptions/{subscription.id}/activate/',
            {'company_email': 'owner@corp.example.com', 'tenant_name': '新公司'},
            format='json',
            **self.auth(user),
        )

        self.assertEqual(resp.status_code, 200)
        subscription.refresh_from_db()
        self.assertIsNotNone(subscription.tenant_id)
        self.assertNotEqual(subscription.tenant_id, dead.id)
        self.assertEqual(subscription.tenant.status, 'active')
        self.assertTrue(subscription.tenant.is_active)

    def test_activate_binds_to_the_tenant_in_the_request_context(self):
        """人在 B 工作空间开通，订阅就该绑 B —— 不是最早加入的 A。

        产品权限是按订阅所在工作空间算的（get_membership_product_scopes 按
        tenant_id 取订阅）。绑错了就会出现「在 B 里付了钱，B 里却没有这个产品」。
        """
        user = self.make_user()
        tenant_a = self.make_tenant('公司 A', owner=user)
        tenant_b = self.make_tenant('公司 B', owner=user)
        member_a = self.make_member(tenant_a, user, role='owner')
        member_b = self.make_member(tenant_b, user, role='owner')
        self.assertLess(member_a.id, member_b.id)  # A 是更早加入的那个
        subscription = self.paid_subscription(user)

        resp = self.client.post(
            f'/api/subscriptions/{subscription.id}/activate/',
            {'company_email': 'owner@corp.example.com', 'tenant_name': '公司 B'},
            format='json',
            **self.auth(user, tenant_id=tenant_b.id),
        )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['tenant_id'], tenant_b.id)
        subscription.refresh_from_db()
        self.assertEqual(subscription.tenant_id, tenant_b.id)

    def test_same_product_can_be_bought_in_another_workspace(self):
        """同一个产品可以在不同工作空间各买一份。

        两家公司各自签约、各自可用。查重要按工作空间算，
        否则「我自己在 A 公司买过」会挡住「B 公司要买」。
        """
        user = self.make_user()
        tenant_a = self.make_tenant('公司 A', owner=user)
        tenant_b = self.make_tenant('公司 B', owner=user)
        self.make_member(tenant_a, user, role='owner')
        self.make_member(tenant_b, user, role='owner')
        Subscription.objects.create(
            user=user,
            plan=self.plan,
            status='active',
            tenant=tenant_a,
            start_date=timezone.now(),
            end_date=timezone.now() + timezone.timedelta(days=30),
        )

        resp = self.client.post(
            '/api/subscriptions/',
            {'plan_id': self.plan.id},
            format='json',
            **self.auth(user, tenant_id=tenant_b.id),
        )
        self.assertEqual(resp.status_code, 201)

        # 回到 A —— 同一个产品已经有活跃订阅，必须被拦住
        resp = self.client.post(
            '/api/subscriptions/',
            {'plan_id': self.plan.id},
            format='json',
            **self.auth(user, tenant_id=tenant_a.id),
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn('活跃订阅', resp.data['error'])

    def test_pending_subscription_is_reused_within_the_same_workspace(self):
        """同一工作空间里同产品只留一笔待支付订阅（防重复下单、重复付款）。"""
        user = self.make_user()
        tenant = self.make_tenant('公司 A', owner=user)
        self.make_member(tenant, user, role='owner')
        pending = Subscription.objects.create(
            user=user, plan=self.plan, status='pending', tenant=tenant,
        )

        resp = self.client.post(
            '/api/subscriptions/',
            {'plan_id': self.plan.id},
            format='json',
            **self.auth(user, tenant_id=tenant.id),
        )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['id'], pending.id)
        self.assertEqual(Subscription.objects.filter(user=user).count(), 1)

    def test_subscription_list_exposes_tenant_name(self):
        """列表里要能看出订阅属于哪个工作空间（前端要按工作空间分开算）。"""
        user = self.make_user()
        tenant = self.make_tenant('示例科技有限公司', owner=user)
        self.make_member(tenant, user, role='owner')
        Subscription.objects.create(
            user=user,
            plan=self.plan,
            status='active',
            tenant=tenant,
            start_date=timezone.now(),
            end_date=timezone.now() + timezone.timedelta(days=30),
        )

        resp = self.client.get('/api/subscriptions/', **self.auth(user))

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]['tenant'], tenant.id)
        self.assertEqual(resp.data[0]['tenant_name'], tenant.name)


class WorkspaceVisibilityTests(WorkspaceTestBase):
    """发票与审计的可见性：普通成员不该看到全公司的钱和别人的操作细节。"""

    def setUp(self):
        super().setUp()
        self.owner = self.make_user()
        self.member = self.make_user()
        self.outsider = self.make_user()

        self.tenant = self.make_tenant('示例科技有限公司', owner=self.owner)
        self.make_member(self.tenant, self.owner, role='owner')
        self.make_member(self.tenant, self.member, role='member')

        self.other_tenant = self.make_tenant('别家科技有限公司', owner=self.outsider)
        self.make_member(self.other_tenant, self.outsider, role='owner')

        self.owner_invoice = InvoiceRequest.objects.create(
            user=self.owner, tenant=self.tenant, invoice_type='normal',
            title='示例科技有限公司', amount=Decimal('99.00'), status='pending',
        )
        self.member_invoice = InvoiceRequest.objects.create(
            user=self.member, tenant=self.tenant, invoice_type='normal',
            title='示例科技有限公司', amount=Decimal('99.00'), status='pending',
        )
        self.outsider_invoice = InvoiceRequest.objects.create(
            user=self.outsider, tenant=self.other_tenant, invoice_type='normal',
            title='别家科技有限公司', amount=Decimal('99.00'), status='pending',
        )

        self.owner_log = AuditLog.objects.create(
            tenant=self.tenant, user=self.owner, action='login',
        )
        self.member_log = AuditLog.objects.create(
            tenant=self.tenant, user=self.member, action='login',
        )
        self.outsider_log = AuditLog.objects.create(
            tenant=self.other_tenant, user=self.outsider, action='login',
        )

    def test_owner_sees_the_whole_company_invoices(self):
        resp = self.client.get('/api/invoices/', **self.auth(self.owner))
        self.assertEqual(resp.status_code, 200)
        ids = {row['id'] for row in resp.data}
        self.assertIn(self.owner_invoice.id, ids)
        self.assertIn(self.member_invoice.id, ids)
        self.assertNotIn(self.outsider_invoice.id, ids)

    def test_member_only_sees_the_invoices_they_submitted(self):
        resp = self.client.get('/api/invoices/', **self.auth(self.member))
        self.assertEqual(resp.status_code, 200)
        ids = {row['id'] for row in resp.data}
        self.assertEqual(ids, {self.member_invoice.id})

    def test_outsider_cannot_see_another_company_invoices(self):
        resp = self.client.get('/api/invoices/', **self.auth(self.outsider))
        self.assertEqual(resp.status_code, 200)
        ids = {row['id'] for row in resp.data}
        self.assertEqual(ids, {self.outsider_invoice.id})

    def test_owner_sees_the_whole_company_audit_log(self):
        resp = self.client.get('/api/audit/logs/', **self.auth(self.owner))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['total'], 2)

    def test_member_only_sees_their_own_audit_entries(self):
        resp = self.client.get('/api/audit/logs/', **self.auth(self.member))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['total'], 1)
        self.assertEqual(resp.data['results'][0]['id'], self.member_log.id)

    def test_audit_detail_uses_the_same_scope_as_the_list(self):
        """列表里看不到的，详情也不该能打开。"""
        resp = self.client.get(
            f'/api/audit/logs/{self.owner_log.id}/', **self.auth(self.member),
        )
        self.assertEqual(resp.status_code, 404)


class AccountDeletionHandoverTests(WorkspaceTestBase):
    """注销账号时，工作空间的所有权要交给还在的人。"""

    def test_ownership_is_handed_over_to_a_remaining_admin(self):
        owner = self.make_user()
        successor = self.make_user()
        tenant = self.make_tenant('要注销的公司', owner=owner)
        self.make_member(tenant, owner, role='owner')
        self.make_member(tenant, successor, role='admin')

        # 审计写入走 transaction.on_commit，TestCase 里不会自动触发，
        # 断言前要显式执行挂起的回调。
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.delete(
                '/api/account/',
                {'password': 'Passw0rd123'},
                format='json',
                **self.auth(owner),
            )

        self.assertEqual(resp.status_code, 200)
        tenant.refresh_from_db()
        self.assertEqual(tenant.owner_id, successor.id)
        self.assertEqual(
            TeamMember.objects.get(tenant=tenant, user=successor).role, 'owner',
        )
        handover = AuditLog.objects.filter(action='tenant_owner_handover').first()
        self.assertIsNotNone(handover)
        self.assertEqual(handover.details.get('new_owner_user_id'), successor.id)

    def test_tenant_is_suspended_when_nobody_is_left(self):
        """一个人都不剩时，租户不该继续挂着一个没人能管的名义。"""
        owner = self.make_user()
        tenant = self.make_tenant('空壳公司', owner=owner)
        self.make_member(tenant, owner, role='owner')

        resp = self.client.delete(
            '/api/account/',
            {'password': 'Passw0rd123'},
            format='json',
            **self.auth(owner),
        )

        self.assertEqual(resp.status_code, 200)
        tenant.refresh_from_db()
        self.assertEqual(tenant.status, 'suspended')


class RegistrationConflictTests(WorkspaceTestBase):
    """注册时的标识冲突：以前要么 500，要么注册成功却永远登不进去。"""

    def make_code(self, identifier, by_phone=True):
        SMSCode.objects.create(
            **({'phone': identifier} if by_phone else {'email': identifier.lower()}),
            code='123456',
            purpose='register',
            expires_at=timezone.now() + timezone.timedelta(minutes=10),
        )

    def test_duplicate_email_is_rejected(self):
        """邮箱不唯一 → 后注册的那个账号永远登不进去。

        登录是按邮箱解析用户的（union(username, email)），
        两个账号共用一个邮箱时，后注册的那个每次登录都落到另一个账号上。
        """
        self.make_user(username='first_user', email='dup@example.com')
        self.make_code('dup@example.com', by_phone=False)

        resp = self.client.post(
            '/api/auth/register/personal/',
            {
                'name': '张三',
                'email': 'dup@example.com',
                'code': '123456',
                'password': 'Passw0rd123',
                'tos_accepted': True,
            },
            format='json',
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn('邮箱', resp.data['error'])
        self.assertEqual(
            User.objects.filter(email__iexact='dup@example.com').count(), 1,
        )

    def test_phone_already_bound_to_another_account_is_rejected(self):
        """手机号已经绑在别的账号上 → 以前建档时撞唯一约束，直接 500。"""
        other = self.make_user(username='admin@example.com', email='admin@example.com')
        AccountProfile.objects.create(
            user=other, account_type='personal', phone='13800009999',
        )
        self.make_code('13800009999')

        resp = self.client.post(
            '/api/auth/register/personal/',
            {
                'name': '李四',
                'phone': '13800009999',
                'code': '123456',
                'password': 'Passw0rd123',
                'tos_accepted': True,
            },
            format='json',
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn('手机号', resp.data['error'])
        self.assertEqual(User.objects.filter(username='13800009999').count(), 0)


class ExpiredSubscriptionTests(WorkspaceTestBase):
    """过期的订阅不该被报成「活跃」。"""

    def setUp(self):
        super().setUp()
        self.user = self.make_user()
        self.expired = Subscription.objects.create(
            user=self.user,
            plan=self.plan,
            status='active',  # 全项目没有代码把它改成 expired
            start_date=timezone.now() - timezone.timedelta(days=60),
            end_date=timezone.now() - timezone.timedelta(days=30),
        )

    def test_me_endpoint_does_not_report_the_expired_subscription(self):
        resp = self.client.get('/api/auth/me/', **self.auth(self.user))
        self.assertEqual(resp.status_code, 200)
        ids = {row['id'] for row in resp.data['subscriptions']}
        self.assertNotIn(self.expired.id, ids)

    def test_subscription_endpoint_reports_inactive(self):
        resp = self.client.get('/api/auth/subscription/', **self.auth(self.user))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'inactive')

    def test_valid_subscription_is_still_reported(self):
        valid = Subscription.objects.create(
            user=self.user,
            plan=self.plan,
            status='active',
            start_date=timezone.now(),
            end_date=timezone.now() + timezone.timedelta(days=30),
        )
        resp = self.client.get('/api/auth/me/', **self.auth(self.user))
        ids = {row['id'] for row in resp.data['subscriptions']}
        self.assertIn(valid.id, ids)


class WorkspaceScopedReadTests(WorkspaceTestBase):
    """读出来的订阅与订单必须属于**当前工作空间**。

    以前这几个端点只按 user 过滤 —— 一个人在 A、B 两家公司各买了一个产品，
    「当前订阅」会报另一个工作空间的套餐与金额（DecisionOps「设置 → 计费」的数据源），
    账单历史里也会混进别家公司的单子。
    """

    def setUp(self):
        super().setUp()
        self.user = self.make_user()
        self.tenant_a = self.make_tenant('A 公司', owner=self.user)
        self.tenant_b = self.make_tenant('B 公司', owner=self.user)
        self.make_member(self.tenant_a, self.user, role='owner')
        self.make_member(self.tenant_b, self.user, role='owner')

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

        # A 的到期更晚 —— 旧实现按 -end_date 取第一条，于是永远返回 A 的那条。
        self.sub_a = self.active_subscription(self.user, self.plan_a, self.tenant_a, days=365)
        self.sub_b = self.active_subscription(self.user, self.plan_b, self.tenant_b, days=30)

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

    def test_subscription_endpoint_reports_the_current_workspace_subscription(self):
        resp = self.client.get(
            '/api/auth/subscription/', **self.auth(self.user, self.tenant_b.id)
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['plan_name'], 'B 公司的 BusinessBuilder')
        self.assertEqual(resp.data['amount'], '198.00')

    def test_subscription_endpoint_follows_the_workspace_switch(self):
        resp = self.client.get(
            '/api/auth/subscription/', **self.auth(self.user, self.tenant_a.id)
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['plan_name'], 'A 公司的 AgenticOrcha')
        self.assertEqual(resp.data['amount'], '99.00')

    def test_me_endpoint_only_lists_the_current_workspace_subscriptions(self):
        resp = self.client.get(
            '/api/auth/me/', **self.auth(self.user, self.tenant_b.id)
        )
        self.assertEqual(resp.status_code, 200)
        ids = {row['id'] for row in resp.data['subscriptions']}
        self.assertEqual(ids, {self.sub_b.id})

    def test_orders_endpoint_only_lists_the_current_workspace_orders(self):
        order_a = self.pay(self.sub_a)
        order_b = self.pay(self.sub_b)
        resp = self.client.get(
            '/api/auth/orders/', **self.auth(self.user, self.tenant_b.id)
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([row['id'] for row in resp.data], [order_b.id])
        self.assertNotIn(order_a.id, [row['id'] for row in resp.data])

    def test_unbound_subscription_counts_as_the_current_workspace(self):
        """还没绑工作空间的那笔（付了钱没点「确认开通」）算当前工作空间的。"""
        unbound = self.active_subscription(self.user, self.plan, None, days=10)
        resp = self.client.get(
            '/api/auth/me/', **self.auth(self.user, self.tenant_b.id)
        )
        ids = {row['id'] for row in resp.data['subscriptions']}
        self.assertIn(unbound.id, ids)

    def test_user_without_a_workspace_still_sees_their_own_subscriptions(self):
        """没有工作空间上下文时不收窄 —— 不能因此把自己的订阅也藏起来。"""
        loner = self.make_user()
        solo = self.active_subscription(loner, self.plan, None, days=10)
        resp = self.client.get('/api/auth/subscription/', **self.auth(loner))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'active')
        resp = self.client.get('/api/auth/me/', **self.auth(loner))
        ids = {row['id'] for row in resp.data['subscriptions']}
        self.assertIn(solo.id, ids)
