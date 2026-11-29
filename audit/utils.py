"""审计日志写入的统一入口。

之前 AuditLog 只有读端（audit/views.py）没有写端 —— 审计表在生产里一行都没有，
出事后没有任何记录可查。这里补上写端，三条硬约束：

1. **写审计不能拖垮业务** —— 审计表写失败只记 server log，不抛回调用方。
   反过来更糟：审计表磁盘满 → 所有写接口一起挂。
2. **只记录已提交的操作** —— 走 ``transaction.on_commit``。
   否则请求后续回滚，审计里却留着「已成功」，那是假证据，比没有更糟。
3. **操作者与租户尽量从 request 推断** —— 每处手写一遍 user/tenant 早晚会漏。
"""
from __future__ import annotations

import logging
import uuid
from typing import Any, Optional

from django.db import transaction

from .models import AuditLog

logger = logging.getLogger(__name__)

_RESOURCE_ID_MAX_LENGTH = 50


def _request_user(request) -> Optional[Any]:
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return user
    return None


def _coerce_uuid(value) -> Optional[uuid.UUID]:
    """把任意形态的租户标识归一成 UUID；形态非法就当没有。

    审计是旁路：畸形 claim 不能顺着查询链路把正常请求打成 500。
    """
    if not value:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _request_tenant(request):
    """从请求的租户上下文解析租户对象。

    优先用已验签 JWT 的 ``tenant_uuid`` claim —— 那才是鉴权真正使用的租户。
    ``request.tenant_id`` 只在客户端发了 ``X-Tenant-Id`` 头时才有值，
    生产审计表 tenant_id 几乎全空就是这么来的（门户与 API 调用方常常不发这个头）。
    """
    from tenants.models import Tenant

    tenant_uuid = _coerce_uuid(getattr(request, "tenant_uuid", None))
    if tenant_uuid is not None:
        tenant = Tenant.objects.filter(tenant_uuid=tenant_uuid).first()
        if tenant is not None:
            return tenant

    tenant_id = getattr(request, "tenant_id", None)
    if not tenant_id:
        return None

    return Tenant.objects.filter(pk=tenant_id).first()


def _resolve_tenant_uuid(tenant, request) -> Optional[uuid.UUID]:
    """审计行归属的租户 UUID（跨产品统一键）。

    优先级：显式传入的 Tenant 对象（权威）→ 已验签 JWT 的 tenant_uuid claim。
    两者都没有就留空 —— 不猜、不硬灌。用户级动作（登录、注册）本来就没有租户归属。
    """
    if tenant is not None:
        value = _coerce_uuid(getattr(tenant, "tenant_uuid", None))
        if value is not None:
            return value

    claim = getattr(request, "tenant_uuid", None) if request is not None else None
    return _coerce_uuid(claim)


def _safe_details(details) -> dict:
    """只保留 JSON 可序列化的内容，避免一条脏数据把整条审计写崩。"""
    if not details:
        return {}
    try:
        import json

        json.dumps(details)
    except (TypeError, ValueError):
        return {'unserializable': repr(details)[:500]}
    return details


def record(
    action: str,
    request=None,
    *,
    user=None,
    tenant=None,
    tenant_uuid=None,
    resource_type: str = "",
    resource_id: Any = "",
    details: Optional[dict] = None,
) -> None:
    """写一条审计记录。

    显式传入的 ``user`` / ``tenant`` 优先于从 request 推断的值 ——
    有些操作的「操作者」不是当前登录者（比如支付回调由支付网关发起）。

    ``tenant_uuid`` 显式传入时优先；否则由 ``tenant`` 或 request 里的已验签
    claim 推导。推导不出来就留空 —— 审计表宁可缺一个键，也不能写一个猜的键。
    """
    if user is None and request is not None:
        user = _request_user(request)
    if tenant is None and request is not None:
        tenant = _request_tenant(request)

    if tenant_uuid is None:
        tenant_uuid = _resolve_tenant_uuid(tenant, request)

    payload = {
        'user': user,
        'tenant': tenant,
        'tenant_uuid': tenant_uuid,
        'resource_type': resource_type or '',
        'resource_id': str(resource_id)[:_RESOURCE_ID_MAX_LENGTH] if resource_id not in (None, '') else '',
        'details': _safe_details(details),
    }

    def _write() -> None:
        try:
            AuditLog.log(action=action, request=request, **payload)
        except Exception:
            logger.exception('审计日志写入失败: action=%s resource=%s:%s', action, resource_type, resource_id)

    transaction.on_commit(_write)
