"""跨租户可见性判定。

写操作要 owner/admin，**读**操作以前一律「在职成员即可」——
于是普通成员能读到全公司的发票抬头、税号、金额，以及审计日志里
其他成员的 IP 与 User-Agent。读写口径不一致本身就是洞。

这里给出统一的判定：谁能「管理」一个租户」，以及「当前请求在哪个工作空间」。
"""
from __future__ import annotations

from django.db.models import Q

MANAGE_ROLES = ('owner', 'admin')


def workspace_claim(request):
    """已验签 JWT 的 ``tenant_id`` claim；没有令牌或没有这个 claim 就是 None。

    单独立一个函数 —— 「这次请求声明自己在哪个工作空间」这件事
    要被判定、也要被留痕单独引用，不能每个调用方各读一遍令牌。
    """
    token = getattr(request, 'auth', None)
    claim = token.get('tenant_id') if hasattr(token, 'get') else None
    if claim in (None, ''):
        return None
    return claim


def current_workspace_membership(request, user):
    """当前请求所在工作空间的成员关系；None = 没有可确定的工作空间。

    口径（**只能有一份**，租户列表、订阅收窄、权限判定都走这里）：

    1. 已验签 JWT 的 ``tenant_id`` claim 优先 —— 那才是鉴权真正使用的租户；
       但必须是他**在职且租户可用**的成员关系，否则视为没有工作空间。
    2. 没有 claim 时退回最早的在职可用成员关系（按成员关系 id = 加入顺序），
       不让数据库返回顺序决定结果。

    注意 claim 失效（成员关系被停用、租户被暂停）时**不**回退到别的租户 ——
    宁可说「没有工作空间」，也别把他算进一个他其实不在的公司。
    """
    if user is None or not getattr(user, 'is_authenticated', False):
        _record_workspace_resolution(request, user, None, 'REJECT_UNAUTHENTICATED', pool=[])
        return None

    from teams.models import TeamMember
    from tenants.eligibility import eligible_tenant_filters

    claim = workspace_claim(request)

    memberships = TeamMember.objects.filter(
        user=user, status='active'
    ).select_related('tenant')

    if claim is not None:
        pool = list(
            memberships.filter(tenant_id=claim, **eligible_tenant_filters()).order_by('id')
        )
        chosen = pool[0] if pool else None
        branch = 'RESOLVED_BY_CLAIM' if chosen is not None else 'REJECT_CLAIM_INVALID'
    else:
        pool = list(memberships.filter(**eligible_tenant_filters()).order_by('id'))
        chosen = pool[0] if pool else None
        branch = (
            'RESOLVED_BY_EARLIEST_MEMBERSHIP' if chosen is not None else 'REJECT_NO_MEMBERSHIP'
        )

    _record_workspace_resolution(request, user, chosen, branch, pool=pool, claim=claim)
    return chosen


def _record_workspace_resolution(request, user, chosen, branch, *, pool, claim=None):
    """工作空间解析判定的留痕。

    这个判定在一个请求里会被问很多次（租户列表、订阅收窄、写入范围、序列化…），
    同一个请求里的答案必然一样 —— 记一次就够，每次都记会把表撑成流水账。
    """
    if request is not None:
        if getattr(request, '_fip_workspace_resolution_recorded', False):
            return
        try:
            request._fip_workspace_resolution_recorded = True
        except Exception:  # pragma: no cover - 只读对象上挂标记失败不该掀桌
            pass

    from audit.judgement import candidate, record_decision, tradeoff

    candidates = [
        candidate(
            m.pk, m.tenant.name,
            selected=(chosen is not None and m.pk == chosen.pk),
            attributes={
                'tenant_id': m.tenant_id,
                'role': m.role,
                'member_id': m.pk,
            },
        )
        for m in pool
    ]

    tradeoffs = []
    if branch == 'RESOLVED_BY_CLAIM':
        tradeoffs.append(tradeoff(
            dimension='workspace_source',
            preferred='按令牌声明的工作空间',
            rejected=['回退到别的在职工空间'],
            rationale='令牌里的 tenant_id 才是鉴权真正使用的工作空间；它失效时宁可没有工作空间',
        ))
    elif branch == 'REJECT_CLAIM_INVALID':
        tradeoffs.append(tradeoff(
            dimension='workspace_source',
            preferred='拒绝：没有可用工作空间',
            rejected=['回退到别的在职工空间'],
            rationale='令牌声明的工作空间已失效，不把他算进一个他其实不在的公司',
        ))
    elif branch == 'RESOLVED_BY_EARLIEST_MEMBERSHIP':
        tradeoffs.append(tradeoff(
            dimension='workspace_source',
            preferred='按成员关系 id 最小（加入最早）',
            rejected=['按数据库返回顺序取第一个'],
            rationale='返回顺序会变，会让同一个人不同时间落到不同公司',
        ))

    record_decision(
        point='workspace_resolution',
        branch=branch,
        subject_type='user',
        subject_id=getattr(user, 'pk', 'anonymous'),
        tenant=getattr(chosen, 'tenant', None),
        action_ref=f"user:{getattr(user, 'pk', '')}",
        action_type='workspace.resolve',
        summary=(
            f'请求落在工作空间「{chosen.tenant.name}」' if chosen is not None
            else '请求没有落在任何工作空间'
        ),
        rejected_reason=(
            None if chosen is not None else
            ('令牌声明的工作空间已失效' if branch == 'REJECT_CLAIM_INVALID'
             else '该用户没有在职且可用的工作空间')
        ),
        candidates=candidates,
        tradeoffs=tradeoffs,
        constraints=[
            f'令牌声明的 tenant_id：{claim if claim is not None else "（无）"}',
            '候选池：该用户在职且租户可用的成员关系，按成员关系 id 排序',
        ],
        principal_user=user,
    )


def workspace_tenant(request, user):
    """当前工作空间对应的 Tenant 对象；定不下工作空间时返回 None。

    与 :func:`current_workspace_membership` 同一口径（不另立一套），
    给「操作发生在某个工作空间里、但对象本身还没绑租户」的写路径用 ——
    比如新订阅还没点开通、订阅还没绑租户。
    """
    membership = current_workspace_membership(request, user)
    return membership.tenant if membership is not None else None


def scope_to_workspace(queryset, request, *, user=None, related_prefix=''):
    """把 queryset 收窄到「当前工作空间 + 还没绑工作空间的」。

    绑到**别的**工作空间的不算。一个人在 A、B 两家公司各买了一个产品，
    「当前订阅」只能报当前工作空间的那笔 —— 否则 DecisionOps 的计费页
    会把另一家公司的产品和金额显示出来（这是安静的数据错，不是崩溃）。

    还没绑工作空间（tenant 为 null）的那笔**算**当前工作空间的：
    付了钱没点「确认开通」的订阅，开通时会按请求里的租户上下文绑上来。
    口径与门户一致（``04UnifiedPortal/src/shared/utils/subscriptions.ts``）。

    related_prefix 指向承载 tenant 外键的那条关系：
    ``''`` = 订阅自身，``'subscription__'`` = 订单 → 订阅。

    **读端点用它，写端点用 :func:`workspace_q`** —— 这里在「无法确定当前
    工作空间」时退回**不收窄**（那是用户自己的数据，不确定时全给他）；
    写操作必须有明确落点，不收窄等于允许改到别的公司头上。
    """
    membership = current_workspace_membership(request, user)
    if membership is None:
        return queryset
    tenant_id = membership.tenant_id
    return queryset.filter(
        Q(**{f'{related_prefix}tenant_id': tenant_id})
        | Q(**{f'{related_prefix}tenant__isnull': True})
    )


def workspace_q(request, user, related_prefix=''):
    """写路径用的过滤条件：当前工作空间 + 还没绑工作空间的那些。

    和 :func:`scope_to_workspace` 的区别只在「**定不下工作空间**」时：

    - 读端点：退回不收窄（用户自己的数据，不确定就先都给他）。
    - 写端点：只允许操作「还没绑工作空间」的那笔。
      宁可少给一个操作，也不该在定不下落点的时候改到某个别的公司头上。

    related_prefix 指向承载 tenant 外键的那条关系：
    ``''`` = 订阅自身，``'subscription__'`` = 订单 → 订阅。
    """
    membership = current_workspace_membership(request, user)
    return workspace_q_of(membership, related_prefix)


def workspace_q_of(membership, related_prefix=''):
    """已经拿到成员关系时的同款过滤条件。

    调用方手里已经有成员关系时走它 —— 省一次查询，更重要的是
    免得两处各算一遍口径（口径分叉过一次，教训还在）。
    """
    relation = related_prefix or ''
    if membership is None:
        return Q(**{f'{relation}tenant__isnull': True})
    return (
        Q(**{f'{relation}tenant_id': membership.tenant_id})
        | Q(**{f'{relation}tenant__isnull': True})
    )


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
