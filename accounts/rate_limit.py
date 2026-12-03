"""认证限流：失败记账 + 封禁判定。

计数落在 ``accounts_auth_throttle`` 表里（原因见 models.AuthThrottle 的说明：
多 worker 下 cache 各进程一份，限流会被乘以 worker 数）。

**两个维度都要限**：只按账号限，攻击者换着账号就能无限试；只按 IP 限，
一个 NAT 出口的公司用户会被连坐。所以账号维度和 IP 维度同时计、同时封 ——
任一维度触发就拒绝。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import AuthThrottle


# 限流维度
SCOPE_PASSWORD_ACCOUNT = 'password_account'
SCOPE_PASSWORD_IP = 'password_ip'
SCOPE_CODE_ATTEMPT = 'code_attempt'
SCOPE_SMS_SEND_IP_MINUTE = 'sms_send_ip_minute'
SCOPE_SMS_SEND_IP_HOUR = 'sms_send_ip_hour'
SCOPE_SMS_SEND_PHONE_MINUTE = 'sms_send_phone_minute'
SCOPE_EMAIL_SEND_IP_MINUTE = 'email_send_ip_minute'
SCOPE_EMAIL_SEND_IP_HOUR = 'email_send_ip_hour'


@dataclass(frozen=True)
class ThrottleDecision:
    """一次限流判定。`retry_after` 是秒，0 表示没有封禁。"""

    allowed: bool
    retry_after: int = 0
    count: int = 0
    limit: int = 0


def _limits() -> dict:
    return getattr(settings, 'AUTH_RATE_LIMIT', {}) or {}


def limit_of(name: str, default: int) -> int:
    """取一项限流配置。配置缺失时用默认值 —— 限流不能因为配置没写就变成不限流。"""
    try:
        return int(_limits().get(name, default))
    except (TypeError, ValueError):
        return default


def throttle_key(*parts: str) -> str:
    """把限流键压成定长摘要。

    键里会带手机号、邮箱、账号名 —— 这些不该以明文躺在表里（表被捞走就等于
    把用户联系方式一起送出去）。摘要还顺带保证键长固定，索引不会因为超长而退化。
    """
    raw = '\x1f'.join(str(p).strip().lower() for p in parts)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def check(scope: str, key: str) -> ThrottleDecision:
    """只看封禁状态，不记账。"""
    row = AuthThrottle.objects.filter(scope=scope, key=key).only(
        'failures', 'blocked_until',
    ).first()
    if row is None or not row.blocked_until:
        return ThrottleDecision(allowed=True)

    now = timezone.now()
    if row.blocked_until <= now:
        return ThrottleDecision(allowed=True)

    retry_after = int((row.blocked_until - now).total_seconds()) + 1
    return ThrottleDecision(allowed=False, retry_after=retry_after, count=row.failures)


def record_failure(
    scope: str,
    key: str,
    *,
    limit: int,
    window_seconds: int,
    block_seconds: int,
) -> ThrottleDecision:
    """记一次失败，必要时封禁。返回封禁后的状态。

    窗口过期 → 失败数归零重新数；封禁到期 → 整段重新开始（用户拿回重试机会）。
    """
    now = timezone.now()
    with transaction.atomic():
        row, _ = AuthThrottle.objects.select_for_update().get_or_create(
            scope=scope,
            key=key,
            defaults={'failures': 0, 'window_started_at': now},
        )

        if row.blocked_until and row.blocked_until <= now:
            # 封禁已到期 —— 重新开始数。
            row.failures = 0
            row.window_started_at = now
            row.blocked_until = None
        elif row.window_started_at + timedelta(seconds=window_seconds) <= now:
            # 窗口过期但没封禁 —— 窗口内的失败不算数了。
            row.failures = 0
            row.window_started_at = now

        row.failures += 1
        if row.failures >= limit:
            row.blocked_until = now + timedelta(seconds=block_seconds)
        row.save(update_fields=[
            'failures', 'window_started_at', 'blocked_until', 'updated_at',
        ])

    if row.blocked_until and row.blocked_until > now:
        retry_after = int((row.blocked_until - now).total_seconds()) + 1
        return ThrottleDecision(
            allowed=False, retry_after=retry_after, count=row.failures, limit=limit,
        )
    return ThrottleDecision(allowed=True, count=row.failures, limit=limit)


def reset(scope: str, key: str) -> None:
    """登录成功 —— 清掉失败计数，别让一次误输把用户锁在门外。"""
    AuthThrottle.objects.filter(scope=scope, key=key).delete()


def reserve(scope: str, key: str, *, limit: int, window_seconds: int) -> ThrottleDecision:
    """占用一次配额（发短信 / 发邮件这类"按量限速"）。

    与 `record_failure` 的区别：这里没有"封禁"概念，只有"窗口内最多 N 次"。
    计数在**动作之前**加 —— 先占坑再发，被拒的请求也占坑（宁可少发，
    也不能因为并发把上限穿过去）。窗口过期后计数归零。
    """
    now = timezone.now()
    with transaction.atomic():
        row, _ = AuthThrottle.objects.select_for_update().get_or_create(
            scope=scope,
            key=key,
            defaults={'failures': 0, 'window_started_at': now},
        )
        if row.window_started_at + timedelta(seconds=window_seconds) <= now:
            row.failures = 0
            row.window_started_at = now
        row.failures += 1
        row.save(update_fields=['failures', 'window_started_at', 'updated_at'])

    count = row.failures
    return ThrottleDecision(
        allowed=count <= limit,
        retry_after=0 if count <= limit else window_seconds,
        count=count,
        limit=limit,
    )
