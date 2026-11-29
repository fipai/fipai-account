"""席位与配额：套餐买多少，租户就有多少。

之前 Tenant.max_users 只有模型默认值 5 —— 买了 100 席的公司实际只有 5 席，
而代码里没有任何地方真正拦人。两个洞叠在一起：钱收多了，人也拦不住。

两个动作必须同时存在，缺一个都不成立：

1. **同步**（订阅激活时）：把套餐配额写回租户；
2. **拦截**（加人/邀请时）：席位满了就明确报错，而不是默默超编。

两条规矩：

- **只升不降**。取消订阅、改套餐都不该把已经在用的人踢出去；
  席位回收靠人显式移除成员。
- **上限不低于现有人数**。配额同步会把 max_users 抬到 max(套餐席位, 当前成员数)，
  否则「套餐只有 5 席却已经有 8 个人」的老租户会被人为卡死。
"""
from __future__ import annotations

from django.utils import timezone


class SeatQuotaExceeded(Exception):
    """席位不够了 —— 抛出方负责把它翻译成给用户看的 400。"""

    def __init__(self, message: str, *, limit: int, used: int):
        super().__init__(message)
        self.message = message
        self.limit = limit
        self.used = used


def tenant_plan_quota(tenant) -> tuple[int, int]:
    """租户当前有效订阅对应的 (席位上限, 月 API 上限)。

    多个产品各买各的套餐时取最大值 —— 宁可宽松，也不要把付费客户挡在门外。
    """
    from subscriptions.models import Subscription

    rows = (
        Subscription.objects.filter(
            tenant_id=tenant.pk,
            status='active',
            end_date__gt=timezone.now(),
        )
        .values_list('plan__max_users', 'plan__max_api_calls')
    )
    max_users = 0
    max_api_calls = 0
    for plan_users, plan_calls in rows:
        max_users = max(max_users, plan_users or 0)
        max_api_calls = max(max_api_calls, plan_calls or 0)
    return max_users, max_api_calls


def active_member_count(tenant) -> int:
    """租户当前在职成员数（已移除的是软删除，不占席）。"""
    from teams.models import TeamMember

    return TeamMember.objects.filter(tenant_id=tenant.pk, status='active').count()


def planned_tenant_quota(tenant) -> tuple[int, int]:
    """同步之后租户应有的 (席位, 月 API)。

    只升不降，且席位不低于现有人数 —— 取消订阅不该把已经在用的人卡住。
    """
    plan_users, plan_calls = tenant_plan_quota(tenant)
    target_users = max(plan_users, active_member_count(tenant), tenant.max_users)
    target_calls = max(plan_calls, tenant.max_api_calls)
    return target_users, target_calls


def sync_tenant_quota(tenant) -> bool:
    """把套餐配额同步到租户。只升不降，且不低于现有人数。"""
    target_users, target_calls = planned_tenant_quota(tenant)

    changed = False
    if target_users != tenant.max_users:
        tenant.max_users = target_users
        changed = True
    if target_calls != tenant.max_api_calls:
        tenant.max_api_calls = target_calls
        changed = True
    if changed:
        tenant.save(update_fields=['max_users', 'max_api_calls', 'updated_at'])
    return changed


def seat_usage(tenant, *, exclude_invitation=None) -> int:
    """已占用席位 = 在职成员 + 尚未过期的待接受邀请。

    待接受邀请也占席 —— 否则管理员可以连发一百条邀请，等人接受了再超编。
    """
    from teams.models import Invitation

    used = active_member_count(tenant)
    pending = Invitation.objects.filter(
        tenant_id=tenant.pk,
        status='pending',
        expires_at__gt=timezone.now(),
    )
    if exclude_invitation is not None:
        pending = pending.exclude(pk=exclude_invitation.pk)
    return used + pending.count()


def assert_seat_available(tenant, *, exclude_invitation=None, requester=None, action_type=None) -> int:
    """席位够不够再来一个人。不够就抛 SeatQuotaExceeded。

    调用方应当在同一个事务里先锁住租户行（lock_tenant_for_seats），
    否则并发加人时可能两个人都通过检查。

    通过与拒绝都留一条判断痕 —— 「为什么加不了人」和「为什么加得上」
    是同一个判定的两面，只留一半就答不全。
    """
    limit = tenant.max_users
    used = seat_usage(tenant, exclude_invitation=exclude_invitation)
    allowed = used + 1 <= limit
    _record_seat_judgement(
        tenant,
        used=used,
        limit=limit,
        allowed=allowed,
        requester=requester,
        action_type=action_type,
    )
    if not allowed:
        raise SeatQuotaExceeded(
            f'工作空间席位已满（{used}/{limit}），请升级套餐或先移除成员',
            limit=limit,
            used=used,
        )
    return used


def _record_seat_judgement(tenant, *, used, limit, allowed, requester=None, action_type=None) -> None:
    from audit.judgement import record_decision

    principal_id = getattr(requester, 'pk', None)
    record_decision(
        point='seat_quota_gate',
        branch='ALLOW' if allowed else 'REJECT_SEAT_FULL',
        subject_type='tenant',
        subject_id=tenant.pk,
        tenant=tenant,
        summary=(
            f'席位占用 {used}/{limit}，允许再加入 1 人'
            if allowed
            else f'席位占用 {used}/{limit}，已满，拒绝再加入 1 人'
        ),
        rejected_reason=None if allowed else f'席位已满（{used}/{limit}）',
        constraints=[
            f'已占用席位 {used}（在职成员 + 未过期待接受邀请）',
            f'租户席位上限 {limit}',
        ],
        action_type=action_type,
        basis_method='rule',
        principal_type='user' if principal_id is not None else 'service',
        principal_id=principal_id if principal_id is not None else 'account.seat_quota',
        principal_display=getattr(requester, 'username', None) if principal_id is not None else None,
    )


def lock_tenant_for_seats(tenant):
    """锁住租户行。必须在事务里调用（PostgreSQL 下否则报错）。"""
    from .models import Tenant

    return Tenant.objects.select_for_update().filter(pk=tenant.pk).first()
