"""
Performance Baseline Tests

验证关键 API 响应时间满足性能基线要求:
- p95 < 500ms for all endpoints

这些测试用于在 CI/CD 中确保性能不回归。

**分位数是怎么算的**（2026-11-07 第 8 轮修）
---------------------------------------------
原来写的是 ``times[int(len(times) * 0.95)]``，样本数 20 时索引正好落在
**最后一个元素**上 —— 所谓的 p95 其实是**最大值**。一次 RDS 网络抖动就能把
发布闸门打红（第 6 轮撞过一次，p95 1185ms；重跑又是 78ms）。
真正的问题不是那一次误报，而是：**经常误报的闸门，人会习惯性忽略它**，
那才是闸门彻底失效。

现在：
- 用**最近秩**分位数（nearest-rank），索引 = ``ceil(q * n) - 1``；
- 样本数 100，p95 落在第 95 小 —— 最慢的 5 个被排除，扛得住偶发抖动；
- **阈值没有往上抬**（仍然是 500ms）。放宽阈值是放水，不是修闸门。
"""
import math
import time
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.jwt import issue_token_pair
from subscriptions.models import Subscription, SubscriptionPlan


def _relaxed_send_rate_limit() -> dict:
    """放开发码的频率限制。

    这组样本要连续打 100 次发码 —— 开着按来源 IP 的频率限制的话，第 4 个
    请求就被挡掉，量到的是"早退"而不是发码路径。限流本身有专门的测试。
    """
    from django.conf import settings

    limits = dict(getattr(settings, 'AUTH_RATE_LIMIT', {}) or {})
    limits.update({
        'SMS_IP_PER_MINUTE': 10000,
        'SMS_IP_PER_HOUR': 10000,
        'SMS_PHONE_PER_MINUTE': 10000,
    })
    return limits

# p95/p99 要落在真正的分位上，样本数不能太少：
# 20 个样本时最近秩 p95 = 第 19 小 = 只排除最慢 1 个；
# 100 个样本时 p95 = 第 95 小 = 排除最慢 5 个。
PERCENTILE_SAMPLES = 100

# 阈值不抬。
THRESHOLD_MS = 500


def percentile(sorted_values, q):
    """最近秩分位数。``sorted_values`` 必须已经排好序。

    index = ceil(q * n) - 1，即「不超过 q 的比例里最靠后的那个观测值」。
    100 个样本时 p95 取第 95 小（不是最大值）。
    """
    if not sorted_values:
        raise ValueError('percentile 至少要有一个样本')
    index = math.ceil(q * len(sorted_values)) - 1
    return sorted_values[max(0, min(index, len(sorted_values) - 1))]


class PercentileMathTests(TestCase):
    """分位数算法本身的护栏 —— 防止有人又改回 ``times[int(n * 0.95)]``。"""

    def test_p95_is_not_the_maximum(self):
        samples = sorted([float(i) for i in range(1, 101)])
        self.assertEqual(percentile(samples, 0.95), 95)
        self.assertLess(percentile(samples, 0.95), max(samples))

    def test_p99_is_not_the_maximum(self):
        samples = sorted([float(i) for i in range(1, 101)])
        self.assertEqual(percentile(samples, 0.99), 99)
        self.assertLess(percentile(samples, 0.99), max(samples))

    def test_single_sample_is_its_own_percentile(self):
        self.assertEqual(percentile([42.0], 0.95), 42.0)

    def test_empty_sample_list_raises(self):
        with self.assertRaises(ValueError):
            percentile([], 0.95)

    def test_old_broken_formula_would_have_been_the_maximum(self):
        """把旧算法写在这里当反面教材：它取到的是最大值。"""
        samples = sorted([float(i) for i in range(1, 21)])
        self.assertEqual(samples[int(len(samples) * 0.95)], max(samples))
        # 新算法在同样 20 个样本下只排除最慢的 1 个 —— 这就是为什么要 100 个样本。
        self.assertEqual(percentile(samples, 0.95), 19)


class PerformanceBaselineTest(TestCase):
    """Performance baseline tests for Account API"""

    def setUp(self):
        self.client = APIClient()
        self.client.raise_request_exception = False
        self.user_model = get_user_model()

        # Create test user
        self.user = self.user_model.objects.create_user(
            username='perf_test_user',
            email='perf@test.com',
            password='testpass123'
        )

        # Create test plan
        self.plan = SubscriptionPlan.objects.create(
            product='datacognis',
            tier='professional',
            name='DataCognis Pro',
            period='monthly',
            price=Decimal('99.00'),
        )

        # Create subscription
        self.subscription = Subscription.objects.create(
            user=self.user,
            plan=self.plan,
            status='active',
        )

        # Generate JWT token
        self.access_token, _ = issue_token_pair(self.user)

    def _auth_headers(self):
        return {'HTTP_AUTHORIZATION': f'Bearer {self.access_token}'}

    def _measure(self, call, iterations=PERCENTILE_SAMPLES):
        """反复调用 ``call()`` 并返回耗时统计。

        集中在一处是为了不让「怎么算 p95」在每个测试里各抄一遍 ——
        旧代码就是这么抄了 5 遍，5 遍都抄错了。
        """
        times = []
        for _ in range(iterations):
            start = time.perf_counter()
            call()
            times.append((time.perf_counter() - start) * 1000)
        ordered = sorted(times)
        return {
            'avg': sum(times) / len(times),
            'min': ordered[0],
            'max': ordered[-1],
            'p95': percentile(ordered, 0.95),
            'p99': percentile(ordered, 0.99),
            'samples': len(times),
        }

    def _assert_under_threshold(self, label, stats):
        print(
            f"\n[Performance] {label} - avg: {stats['avg']:.2f}ms, "
            f"p95: {stats['p95']:.2f}ms, p99: {stats['p99']:.2f}ms, "
            f"max: {stats['max']:.2f}ms (n={stats['samples']})"
        )
        self.assertLess(
            stats['p95'], THRESHOLD_MS,
            f"{label} p95 response time {stats['p95']:.2f}ms "
            f"exceeds {THRESHOLD_MS}ms threshold",
        )

    def test_auth_me_response_time(self):
        """验证 /api/auth/me/ 响应时间 p95 < 500ms"""
        self.client.get('/api/auth/me/', **self._auth_headers())  # Warm up

        def call():
            resp = self.client.get('/api/auth/me/', **self._auth_headers())
            self.assertEqual(resp.status_code, 200)

        self._assert_under_threshold('/api/auth/me/', self._measure(call))

    def test_subscriptions_list_response_time(self):
        """验证 /api/subscriptions/ 响应时间 p95 < 500ms"""
        self.client.get('/api/subscriptions/', **self._auth_headers())  # Warm up

        def call():
            resp = self.client.get('/api/subscriptions/', **self._auth_headers())
            self.assertEqual(resp.status_code, 200)

        self._assert_under_threshold('/api/subscriptions/', self._measure(call))

    def test_tenants_list_response_time(self):
        """验证 /api/tenants/ 响应时间 p95 < 500ms"""
        self.client.get('/api/tenants/', **self._auth_headers())  # Warm up

        def call():
            resp = self.client.get('/api/tenants/', **self._auth_headers())
            self.assertEqual(resp.status_code, 200)

        self._assert_under_threshold('/api/tenants/', self._measure(call))

    def test_payments_list_response_time(self):
        """验证 /api/payments/ 响应时间 p95 < 500ms"""
        self.client.get('/api/payments/', **self._auth_headers())  # Warm up

        def call():
            resp = self.client.get('/api/payments/', **self._auth_headers())
            self.assertEqual(resp.status_code, 200)

        self._assert_under_threshold('/api/payments/', self._measure(call))

    @override_settings(AUTH_RATE_LIMIT=_relaxed_send_rate_limit())
    def test_send_code_response_time(self):
        """验证 /api/auth/send-code/ 响应时间 p95 < 500ms。

        **这一条原来是假的**：手机号写成 10 位（``1380000{100+i}``），
        序列化器的 ``^1[3-9]\\d{9}$`` 直接把它拒掉 —— 测的是「格式不对被拒」，
        连视图都没进去，而且没断言状态码，所以一直绿着。

        现在打的是真实路径：合法 11 位手机号 + purpose=register（不需要绑账号）
        + mock 短信网关。**注意这里量到的是服务端耗时，不含阿里云网关往返** ——
        真网关 RTT 只能在生产测，本地测不出来。
        """
        # 每个手机号只发一次，否则会撞上每日 30 次的限额（后面的请求直接 429，
        # 量到的是「早退」而不是发码路径）。多备一个给 warm-up 用。
        phones = [f'138{i:08d}' for i in range(PERCENTILE_SAMPLES + 1)]
        state = {'index': 0}

        with patch('accounts.views.get_sms_client') as mock_client:
            mock_client.return_value.send_code.return_value = {'code': 0, 'message': 'success'}

            def call():
                resp = self.client.post('/api/auth/send-code/', {
                    'phone': phones[state['index']],
                    'purpose': 'register',
                }, format='json')
                self.assertEqual(resp.status_code, 200)
                state['index'] += 1

            call()  # Warm up
            stats = self._measure(call)

        self._assert_under_threshold('/api/auth/send-code/', stats)

    def test_concurrent_requests_no_errors(self):
        """验证连续请求不会导致错误（串行测试，并发在 locustfile.py 中测试）"""
        errors = []
        for _ in range(20):
            resp = self.client.get('/api/auth/me/', **self._auth_headers())
            if resp.status_code >= 500:
                errors.append(f'Status {resp.status_code}')

        print(f"\n[Sequential] Made 20 requests with {len(errors)} errors")
        self.assertEqual(len(errors), 0, f'Errors occurred: {errors[:5]}')
