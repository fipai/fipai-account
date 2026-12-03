"""一次性验证码的校验 —— 带尝试次数记账。

验证码是 6 位数字（100 万组合）、5 分钟内有效，而且它**就是登录凭据本身**。
没有尝试次数上限时，一次爆破就能把它猜出来 —— 短信通道还顺手帮你把这
100 万条请求都发得出去。所以校验要走两道闸：

1. 单条验证码最多试 ``CODE_MAX_ATTEMPTS`` 次（记在 ``SMSCode.attempts`` 上）。
   超了这条码作废，用户重新申请。
2. 同一标识（手机号 / 邮箱）+ 用途的失败次数累计到 ``CODE_FAILURES`` 就锁
   ``CODE_BLOCK_SECONDS`` —— 堵住"每次重新申请一条新码"这条绕法。

对比密码用 ``compare_digest``：比对时间随字符逐位累加的话，攻击者能靠
响应时间差一位一位试出来。
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from .models import SMSCode
from .rate_limit import (
    SCOPE_CODE_ATTEMPT,
    ThrottleDecision,
    check,
    limit_of,
    record_failure,
    reset,
    throttle_key,
)


CODE_OK = 'ok'
CODE_INVALID = 'invalid'
CODE_EXHAUSTED = 'exhausted'
CODE_LOCKED = 'locked'


@dataclass(frozen=True)
class CodeVerification:
    ok: bool
    row: SMSCode | None = None
    reason: str = CODE_INVALID
    retry_after: int = 0


def _max_attempts() -> int:
    return limit_of('CODE_MAX_ATTEMPTS', 5)


def _identifier_key(identifier_value: str, purpose: str, *, by_phone: bool) -> str:
    field = 'phone' if by_phone else 'email'
    return throttle_key(field, identifier_value, purpose)


def _record_failure(scope_key: str) -> ThrottleDecision:
    return record_failure(
        SCOPE_CODE_ATTEMPT,
        scope_key,
        limit=limit_of('CODE_FAILURES', 10),
        window_seconds=limit_of('CODE_WINDOW_SECONDS', 15 * 60),
        block_seconds=limit_of('CODE_BLOCK_SECONDS', 15 * 60),
    )


def verify_code(
    identifier_value: str,
    code: str,
    purpose: str,
    *,
    by_phone: bool,
) -> CodeVerification:
    """校验一次性验证码；命中就把这条码标记为已用。

    返回 `CodeVerification`：调用方据此区分"验证码不对"（400）和
    "试太多了"（429）—— 两者对用户是完全不同的指引。
    """
    field = 'phone' if by_phone else 'email'
    value = identifier_value if by_phone else identifier_value.strip().lower()
    scope_key = _identifier_key(value, purpose, by_phone=by_phone)

    decision = check(SCOPE_CODE_ATTEMPT, scope_key)
    if not decision.allowed:
        return CodeVerification(False, None, CODE_LOCKED, decision.retry_after)

    now = timezone.now()
    with transaction.atomic():
        candidates = list(
            SMSCode.objects.select_for_update()
            .filter(
                **{field: value},
                purpose=purpose,
                is_used=False,
                expires_at__gt=now,
            )
            .order_by('-created_at')
        )

        if not candidates:
            failure = _record_failure(scope_key)
            if not failure.allowed:
                return CodeVerification(False, None, CODE_LOCKED, failure.retry_after)
            return CodeVerification(False, None, CODE_INVALID)

        match = next((c for c in candidates if secrets.compare_digest(c.code, code)), None)
        if match is None:
            # 记在最新那条上 —— 用户手上拿的是最新发的那条。
            latest = candidates[0]
            latest.attempts += 1
            latest.save(update_fields=['attempts'])

            exhausted = latest.attempts >= _max_attempts()
            if exhausted:
                # 这条码（以及同一标识下还挂着的其它码）一起作废。
                SMSCode.objects.filter(pk__in=[c.pk for c in candidates]).update(is_used=True)

            failure = _record_failure(scope_key)
            if exhausted:
                return CodeVerification(False, None, CODE_EXHAUSTED, failure.retry_after)
            if not failure.allowed:
                return CodeVerification(False, None, CODE_LOCKED, failure.retry_after)
            return CodeVerification(False, None, CODE_INVALID)

        match.is_used = True
        match.save(update_fields=['is_used'])

    reset(SCOPE_CODE_ATTEMPT, scope_key)
    return CodeVerification(True, match, CODE_OK)


def invalidate_codes(identifier_value: str, purpose: str, *, by_phone: bool) -> int:
    """作废某个标识下还挂着的验证码（用户重发时用得上）。"""
    field = 'phone' if by_phone else 'email'
    value = identifier_value if by_phone else identifier_value.strip().lower()
    return SMSCode.objects.filter(
        **{field: value}, purpose=purpose, is_used=False,
    ).update(is_used=True)


def code_window_hint() -> int:
    """验证码有效期（分钟）—— 报错文案里告诉用户还剩多久。"""
    from django.conf import settings

    return int(getattr(settings, 'SMS_CODE_EXPIRE_MINUTES', 5))


__all__ = [
    'CODE_OK',
    'CODE_INVALID',
    'CODE_EXHAUSTED',
    'CODE_LOCKED',
    'CodeVerification',
    'verify_code',
    'invalidate_codes',
]
