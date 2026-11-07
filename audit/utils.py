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


def _request_tenant(request):
    """从请求的租户上下文解析租户对象。"""
    tenant_id = getattr(request, "tenant_id", None)
    if not tenant_id:
        return None
    from tenants.models import Tenant

    return Tenant.objects.filter(pk=tenant_id).first()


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
    resource_type: str = "",
    resource_id: Any = "",
    details: Optional[dict] = None,
) -> None:
    """写一条审计记录。

    显式传入的 ``user`` / ``tenant`` 优先于从 request 推断的值 ——
    有些操作的「操作者」不是当前登录者（比如支付回调由支付网关发起）。
    """
    if user is None and request is not None:
        user = _request_user(request)
    if tenant is None and request is not None:
        tenant = _request_tenant(request)

    payload = {
        'user': user,
        'tenant': tenant,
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
