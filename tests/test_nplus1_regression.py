"""列表接口的查询条数必须是**常数**，不能随行数增长。

第 8 轮实测发现的 N+1：``/api/subscriptions/`` 的 queryset 没有 select_related，
序列化时 ``plan_detail`` 走 plan 外键、``tenant_name`` 走 tenant 外键 ——
每行两次额外查询。实测 1 笔订阅 5 条查询、5 笔 13 条、10 笔 23 条 = **3 + 2N**。

生产上这是实打实的延迟：每一笔额外查询都是一次到 RDS 的往返。
公司管理员订阅多了，列表接口就线性变慢 —— 而且慢的部分不在任何一条
性能基线的告警里（那条基线当时测的是同一个接口，但它把 p95 算成了最大值，
真正的抖动反而会先把它打红，让人以为是网络问题）。

**断言方式**：不比绝对条数（认证查询会变），比「1 行」和「10 行」的条数是否相等。
相等 = 常数 = 没有 N+1。
"""
import datetime

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.jwt import issue_token_pair
from subscriptions.models import Subscription, SubscriptionPlan
from tenants.models import Tenant

User = get_user_model()


class SubscriptionListQueryShapeTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.raise_request_exception = False
        self.user = User.objects.create_user(
            username='nplus1_user', email='nplus1@example.com', password='Passw0rd123',
        )
        self.tenant = Tenant.objects.create(
            name='N+1 Tenant', slug='nplus1-tenant', owner=self.user,
            status='active', is_active=True,
        )
        self.plan = SubscriptionPlan.objects.create(
            product='datacognis', tier='professional', period='monthly',
            name='DC Pro', price='99.00',
        )
        self.token, _ = issue_token_pair(self.user, tenant_id=self.tenant.id)

    def _add_subscriptions(self, count):
        for _ in range(count):
            Subscription.objects.create(
                user=self.user, plan=self.plan, tenant=self.tenant, status='active',
                start_date=timezone.now(),
                end_date=timezone.now() + datetime.timedelta(days=30),
            )

    def _query_count(self):
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(
                '/api/subscriptions/',
                HTTP_AUTHORIZATION=f'Bearer {self.token}',
            )
        self.assertEqual(resp.status_code, 200)
        return len(ctx.captured_queries)

    def test_query_count_does_not_grow_with_row_count(self):
        """1 行和 10 行的查询条数必须一样 —— 不一样就是 N+1 回来了。"""
        self._add_subscriptions(1)
        with_one = self._query_count()

        self._add_subscriptions(9)
        with_ten = self._query_count()

        self.assertEqual(
            with_one, with_ten,
            f'查询条数随行数增长了（1 行 {with_one} 条 → 10 行 {with_ten} 条），N+1 回来了',
        )

    def test_query_count_is_small(self):
        """绝对条数也不该多：认证 2 条 + 列表 1 条（JOIN 出来）就够。"""
        self._add_subscriptions(5)
        self.assertLessEqual(
            self._query_count(), 6,
            '列表查询条数偏多 —— 序列化时可能又在逐行取关联',
        )
