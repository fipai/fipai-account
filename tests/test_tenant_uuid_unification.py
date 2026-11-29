"""跨产品租户键（tenant_uuid）在审计里的落库口径。

统一租户键是让「跨产品审计汇总」跑起来的前提：各产品的审计表必须
用同一个租户标识，否则汇总只能按各产品自己的说法拼。

这里的断言覆盖三条判定：
1. 显式传入的租户对象最权威 —— 直接取它的 tenant_uuid。
2. 否则用已验签 JWT 的 tenant_uuid claim（认证时挂到 request 上）。
3. 都拿不到就留空 —— 不猜。猜出来的键会把两家公司的审计混在一起。
"""
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase

from accounts.authentication import _attach_tenant_uuid
from audit.models import AuditLog
from audit.utils import record
from tenants.models import Tenant

User = get_user_model()


class FakeRequest:
    """只带审计写入需要的属性的请求替身。"""

    def __init__(self, user=None, tenant_uuid=None, tenant_id=None):
        self.user = user
        self.META = {'REMOTE_ADDR': '127.0.0.1', 'HTTP_USER_AGENT': 'test'}
        if tenant_uuid is not None:
            self.tenant_uuid = tenant_uuid
        if tenant_id is not None:
            self.tenant_id = tenant_id


class TenantUuidAuditWriteTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='13800000000', password='testpass123')
        self.tenant = Tenant.objects.create(name='FIP.AI', slug='fipai-platform')
        self.other_tenant = Tenant.objects.create(name='Other', slug='other-co')

    def _write(self, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            record('team_invite', **kwargs)
        return AuditLog.objects.latest('id')

    def test_explicit_tenant_writes_its_uuid(self):
        """显式传租户对象 ⇒ 落它的 tenant_uuid。"""
        log = self._write(user=self.user, tenant=self.tenant)

        self.assertEqual(log.tenant, self.tenant)
        self.assertEqual(log.tenant_uuid, self.tenant.tenant_uuid)

    def test_request_claim_used_when_no_explicit_tenant(self):
        """没传租户 ⇒ 用已验签 claim。"""
        request = FakeRequest(user=self.user, tenant_uuid=self.other_tenant.tenant_uuid)

        log = self._write(request=request)

        self.assertEqual(log.tenant, self.other_tenant)
        self.assertEqual(log.tenant_uuid, self.other_tenant.tenant_uuid)

    def test_explicit_tenant_wins_over_request_claim(self):
        """显式传租户优先于请求上下文。"""
        request = FakeRequest(user=self.user, tenant_uuid=self.other_tenant.tenant_uuid)

        log = self._write(request=request, tenant=self.tenant)

        self.assertEqual(log.tenant, self.tenant)
        self.assertEqual(log.tenant_uuid, self.tenant.tenant_uuid)

    def test_without_any_tenant_leaves_uuid_empty(self):
        """用户级动作（登录、注册）没有租户归属 ⇒ 留空，不硬灌。"""
        request = FakeRequest(user=self.user)

        log = self._write(request=request)

        self.assertIsNone(log.tenant)
        self.assertIsNone(log.tenant_uuid)

    def test_malformed_claim_does_not_break_the_write(self):
        """畸形 claim 不能把正常请求打成 500 —— 审计是旁路。"""
        request = FakeRequest(user=self.user, tenant_uuid='not-a-uuid')

        log = self._write(request=request)

        self.assertIsNone(log.tenant_uuid)


class TenantClaimAttachTests(TestCase):
    """认证层把已验签的 tenant_uuid claim 挂到 request 上。"""

    def test_valid_claim_is_attached(self):
        request = FakeRequest()
        tenant_uuid = uuid.uuid4()

        _attach_tenant_uuid(request, {'tenant_uuid': str(tenant_uuid)})

        self.assertEqual(request.tenant_uuid, tenant_uuid)

    def test_malformed_claim_is_not_attached(self):
        request = FakeRequest()

        _attach_tenant_uuid(request, {'tenant_uuid': 'not-a-uuid'})

        self.assertFalse(hasattr(request, 'tenant_uuid'))

    def test_missing_claim_is_not_attached(self):
        request = FakeRequest()

        _attach_tenant_uuid(request, {})

        self.assertFalse(hasattr(request, 'tenant_uuid'))
