"""跨租户可见性判定。

写操作要 owner/admin，**读**操作以前一律「在职成员即可」——
于是普通成员能读到全公司的发票抬头、税号、金额，以及审计日志里
其他成员的 IP 与 User-Agent。读写口径不一致本身就是洞。

这里给出统一的判定：谁能「管理」一个租户。
"""
from __future__ import annotations

MANAGE_ROLES = ('owner', 'admin')


def managed_tenant_ids(user):
    """返回这个用户以 owner/admin 身份管理的租户 id 列表。

    只认在职成员关系、且租户本身处于可用状态（trial/active 且 is_active）。
    平台运营（is_staff）能看全部租户的数据 —— 发票队列、审计追溯都要用，
    而这两块目前没有别的入口。
    """
    if user is None or not getattr(user, 'is_authenticated', False):
        return []

    if getattr(user, 'is_staff', False):
        from tenants.models import Tenant

        return list(
            Tenant.objects.filter(is_active=True).values_list('id', flat=True)
        )

    from teams.models import TeamMember
    from tenants.eligibility import eligible_tenant_filters

    return list(
        TeamMember.objects.filter(
            user=user,
            status='active',
            role__in=MANAGE_ROLES,
            **eligible_tenant_filters(),
        ).values_list('tenant_id', flat=True)
    )


def can_manage_tenant(user, tenant_id) -> bool:
    """这个人能不能管理这个租户。"""
    if tenant_id is None:
        return False
    return tenant_id in managed_tenant_ids(user)
