"""Account 判定点的规则集描述 —— 指纹算的是「哪份规则集生效过」。

每个判定点一份描述。描述里只放**规则本身**（阈值、优先级、判据），
不放任何输入相关的量（当前成员数、当前席位占用、这次请求是谁发起的）——
那些是输入，变了不代表规则换了。输入进 ``basis.constraints`` /
``candidates`` / ``outcome``。

值可以是常量，也可以是函数（每次取描述时求值）—— 配置项会变的规则
（比如每小时验证码上限）用函数，读的是生效时的真实值，配置一改指纹就跟着变，
「哪份规则集生效过」才答得对。

**指纹相同 ⇒ 规则内容等价；指纹不同 ⇒ 规则换过。**
它证明的是「规则没变」，不是「规则是对的」。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Union

from fipai.products import PRODUCT_KEYS

Ruleset = Union[Dict[str, Any], Callable[[], Dict[str, Any]]]


def _email_hourly_limit() -> Dict[str, Any]:
    """验证码小时上限是配置项 —— 指纹必须跟着生效值走。"""
    from django.conf import settings

    return {
        'point': 'email_code_hourly_limit',
        'window': '1 hour',
        'limit': getattr(settings, 'EMAIL_CODE_HOURLY_LIMIT', 5),
        'counter': 'SMSCode.email + purpose 的行数',
    }


def _two_factor_max_attempts() -> Dict[str, Any]:
    from accounts.models import LoginChallenge

    return {
        'point': 'two_factor_lockout',
        'max_attempts': LoginChallenge.MAX_ATTEMPTS,
        'counter': 'LoginChallenge.attempts',
        'factor_order': ['totp', 'backup_code'],
    }


RULESETS: Dict[str, Ruleset] = {
    # ── 授权与配额 ─────────────────────────────────────────────────
    'tenant_owner_handover': {
        'point': 'tenant_owner_handover',
        'priority': ['owner', 'admin', 'any_active_member'],
        'tie_break': '成员关系 id 最小（= 加入最早）',
        'pool': '同租户 status=active 且不是被注销者的成员',
        'fallback': '候选池为空 → 租户置 suspended',
    },
    'member_product_permission_update': {
        'point': 'member_product_permission_update',
        'semantics': '{} = 继承公司全部产品；非空 = 严格白名单（access 必须为 true）',
        'shape': '{product: {"access": bool}}（显式写全，不留歧义）',
        'known_products': list(PRODUCT_KEYS),
        'guards': [
            'admin 不得修改 owner 的产品权限',
            '不得修改自己的产品权限',
            '授权映射形状非法（未知产品 / access 非布尔）→ 拒绝',
        ],
        'method': 'manual',
    },
    'member_role_update': {
        'point': 'member_role_update',
        'role_pool': ['viewer', 'member', 'admin', 'owner'],
        'role_rank': ['viewer', 'member', 'admin', 'owner'],
        'guards': [
            '无效角色 → 拒绝',
            '请求者不是该租户在职 owner/admin → 拒绝',
            'admin 不得修改 owner',
            '不得自我提升权限',
            'admin 不得授予 owner',
            '必须保留至少一个在职 owner',
        ],
    },
    'seat_quota_gate': {
        'point': 'seat_quota_gate',
        'used': '在职成员数 + 未过期的待接受邀请数',
        'rule': 'used + 1 > tenant.max_users → 拒绝',
        'quota_sync': 'max(套餐席位, 在职成员数, tenant.max_users)（只升不降）',
    },
    'invitation_joinability': {
        'point': 'invitation_joinability',
        'checks': [
            '邀请状态必须是 pending',
            '租户必须可用（is_active 且 status ∈ trial/active）',
            '邀请人必须仍是在职 owner/admin',
            '邀请未过期',
            '受邀人不能已是该租户在职成员',
            '邀请指定了邮箱时，邮箱必须一致',
            '邀请指定了手机号时，手机号必须一致',
        ],
    },
    'subscription_activation_binding': {
        'point': 'subscription_activation_binding',
        'binding': '优先当前工作空间（JWT tenant_id claim）；定不下时退回最早的在职可用工作空间',
        'pool': '用户在可用租户里的在职成员关系，按 id 排序',
        'fallback': '一个都没有 → 新建租户',
    },
    'subscription_dedup_gate': {
        'point': 'subscription_dedup_gate',
        'scope': '当前工作空间 + 同一产品',
        'active': '同一产品已有活跃订阅 → 拒绝',
        'pending': '同一套餐复用同一笔；换套餐且无在飞支付订单才允许改',
    },
    'product_access_resolution': {
        'point': 'product_access_resolution',
        'rule': '公司已开通产品 ∩ 成员授权白名单',
        'inherit': 'product_permissions 为空 = 继承公司全部产品',
        'source': '该租户的活跃订阅 + 成员 product_permissions',
    },

    # ── 频控 ───────────────────────────────────────────────────────
    'two_factor_lockout': _two_factor_max_attempts,
    'sms_daily_limit': {
        'point': 'sms_daily_limit',
        # 窗口起算点是 timezone.now().replace(hour=0) —— USE_TZ=True 下那是
        # **UTC 零点**（东八区 08:00），不是本地零点。描述照代码写，
        # 不照想象写：指纹要能证明「哪份规则生效过」。
        'window': 'UTC 自然日（00:00 UTC 起算）',
        'limit': 30,
        'counter': 'SMSCode.phone 在窗口内的行数',
    },
    'email_code_hourly_limit': _email_hourly_limit,

    # ── 账务 ───────────────────────────────────────────────────────
    'payment_callback_trust_gate': {
        'point': 'payment_callback_trust_gate',
        'checks': [
            '网关验签/解密必须通过',
            '必须带出订单号',
            '本地必须存在这笔订单',
            '网关必须与订单一致',
            '金额必须与订单一致',
            '已支付订单的交易号不得变更',
            '交易号不得为空',
            '交易号不得已被别的订单占用',
        ],
        'outcomes': [
            'ALLOW：核对全过，订单转为已支付',
            'ALREADY_SETTLED：核对全过，但订单此前已不是待支付（重复回调）',
            'ACCEPTED_NOT_PAID：核对全过，但回调状态不是已支付 —— 不改状态',
        ],
    },
    'billing_amount_selection': {
        'point': 'billing_amount_selection',
        'rule': '月付取 plan.price；年付取 plan.yearly_price',
    },
    'payment_order_reuse': {
        'point': 'payment_order_reuse',
        'rule': '同订阅同网关的待支付订单且有 pay_url → 复用；没有 pay_url → 关掉重开',
    },

    # ── 其它 ───────────────────────────────────────────────────────
    'account_deletion_state': {
        'point': 'account_deletion_state',
        'rule': '存在 pending/approved/completed 的注销申请 → 拒绝再开一条；rejected → 开新的一条',
    },
    'wechat_identity_resolution': {
        'point': 'wechat_identity_resolution',
        'rule': '优先按 unionid 匹配，其次 openid；匹配不到 → 去绑定/注册，不自动开户',
    },
    'enterprise_uscc_uniqueness': {
        'point': 'enterprise_uscc_uniqueness',
        'rule': '统一社会信用代码全局唯一（大小写归一为大写）',
    },
    'workspace_resolution': {
        'point': 'workspace_resolution',
        'rule': 'JWT tenant_id claim 优先（须是在职可用成员关系）；无 claim 时取最早的在职可用成员关系',
        'fallback': 'claim 失效时不回退到别的租户',
    },
    'audit_log_visibility': {
        'point': 'audit_log_visibility',
        'rule': '自己提交的记录 + 自己能管理的租户的记录',
        'manage_roles': ['owner', 'admin'],
        'platform_staff': '平台运营（is_staff）能看全部启用租户的记录',
        'branches': {
            'ALLOW_SCOPE': '列表：本次查询的可见范围',
            'ALLOW_MANAGED_TENANT': '详情：凭租户管理身份可见',
            'ALLOW_OWN_RECORD': '详情：凭本人提交可见',
            'ALLOW_MANAGED_TENANT_AND_OWN_RECORD': '详情：两条依据都成立',
            'REJECT_NOT_VISIBLE': '详情：不在可见范围里（按 404 处理，不暴露记录是否存在）',
            'REJECT_NOT_FOUND': '详情：记录不存在',
        },
    },
}


def resolve_ruleset(point: str) -> Dict[str, Any]:
    """取某个判定点的规则集描述（求值函数型）。"""
    ruleset = RULESETS.get(point)
    if callable(ruleset):
        return ruleset()
    return ruleset or {}
