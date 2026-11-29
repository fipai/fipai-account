"""判断留痕 —— 一次判定落库之后的那一行。

跨产品口径（与 DataCognis / DecisionOps / BizGen / AgenticOrcha 同）：

- **索引列是文档的投影，不是另存一份。** 本模块的落库只从已经生成好的文档里读
  basis_method / basis_rule_ref / confidence / simulation_is_mock，绝不接受调用方
  各传各的值 —— 同一件事记两遍必然分叉。
- **candidates 显式空数组 = 候选池为 0**；tradeoffs 显式空数组 = 没有互斥方案之间的
  取舍。没有就不硬凑，也不省略键。
- **confidence 恒 1.0**：它说的是「这个决定已被拍定、不再有概率性推理」，
  **不是**「结论正确」。
- **simulation.is_mock 说的是「这次判断本身是不是模拟出来的」**。
- **键始终在，不适用时为 null**：键在而值为 null 与省略键是两种口径。

指纹算法与其他产品一致：规范化 JSON（键字典序 + 紧凑分隔符 + 数字归一 +
不转义非 ASCII）→ SHA-256 → ``sha256:<hex>``。这套规范化由 DecisionOps 的 Java
实现与 AgenticOrcha 的 Python 实现用同一份载荷对锁过（见 DecisionOps 的
``CrossProductFingerprintTest``）—— 两套算法并存，``sha256:`` 前缀就意味着两件事。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import uuid
from decimal import Decimal
from typing import Any, Dict, List, Optional

from django.db import transaction
from django.utils import timezone as dj_timezone

logger = logging.getLogger(__name__)

PRODUCT_SCOPE = 'account'
SERVICE_NAME = 'account'

#: 置信度恒为 1 —— 表达「判定是确定性的 / 已被拍定」，不是「判定是对的」。
CONFIDENCE_SCORE = 1.0

MAX_CONSTRAINT = 200
MAX_SUMMARY = 2000
MAX_REJECTED = 1000
MAX_LABEL = 200
MAX_RATIONALE = 1000
MAX_ID = 128


# ── 指纹 ─────────────────────────────────────────────────────────────


def canonical(value: Any) -> str:
    """规范化 JSON：键字典序 + 紧凑分隔符 + 数字归一 + 不转义非 ASCII。

    与 DecisionOps 的 ``RuleIdentityService.canonical``、AgenticOrcha 的
    ``shared.judgement.canonical`` 同一套语义 —— 同一个 payload 在任何产品算出的
    指纹必须一样，否则 ``sha256:`` 前缀就意味着两件事。

    数字要归一（65.0 与 65 算同一个指纹）：否则「改了写法」会被误报成
    「规则变了」。
    """
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float, Decimal)):
        return _canonical_number(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, dict):
        items = sorted((str(k), v) for k, v in value.items())
        return '{' + ','.join(
            f'{json.dumps(k, ensure_ascii=False)}:{canonical(v)}' for k, v in items
        ) + '}'
    if isinstance(value, (list, tuple)):
        return '[' + ','.join(canonical(v) for v in value) + ']'
    return json.dumps(str(value), ensure_ascii=False)


def _canonical_number(value: Any) -> str:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return json.dumps(str(value))
    try:
        return format(Decimal(str(value)).normalize(), 'f')
    except Exception:
        return str(value)


def fingerprint_of(payload: Any) -> str:
    """内容指纹 —— ``sha256:<hex>``。"""
    return 'sha256:' + hashlib.sha256(canonical(payload).encode('utf-8')).hexdigest()


# ── 文档构造的小工具 ─────────────────────────────────────────────────


def resource_ref(resource_type: str, resource_id: Any, resource_version: Any) -> Dict[str, Any]:
    """资源引用（契约层 resource-ref.schema.json）。

    ``resource_version`` 用被判断对象最后一次变更的时刻 —— 判断是针对**那一刻
    的内容**做的，内容改了以后能看出「这行判定看的是哪一版」。
    """
    return {
        'source_product': PRODUCT_SCOPE,
        'resource_type': resource_type,
        'resource_id': str(resource_id),
        'resource_version': str(resource_version),
    }


def candidate(
    candidate_id: Any,
    label: str,
    *,
    score: Optional[float] = None,
    selected: bool = False,
    attributes: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """一个候选。"""
    item: Dict[str, Any] = {
        'candidate_id': str(candidate_id),
        'label': _truncate(label, MAX_LABEL),
        'selected': bool(selected),
        'attributes': attributes or {},
    }
    if score is not None:
        item['score'] = float(score)
    return item


def tradeoff(
    dimension: str,
    preferred: str,
    rejected: Optional[List[str]],
    rationale: str,
) -> Dict[str, Any]:
    """一条被显式权衡掉的维度。"""
    return {
        'dimension': dimension,
        'preferred': _truncate(preferred, MAX_LABEL),
        'rejected': [_truncate(r, MAX_LABEL) for r in (rejected or [])],
        'rationale': _truncate(rationale, MAX_RATIONALE),
    }


def selected_candidate_id(candidates: List[Dict[str, Any]]) -> Optional[str]:
    """被选中的候选 id —— 候选池里**恰好**有一个被选中时才有答案。

    多个被选中时没有单一胜者，指一个就是把「选了这些」说成「选了这个」。
    """
    found: Optional[str] = None
    for item in candidates or []:
        if item.get('selected'):
            if found is not None:
                return None
            found = str(item.get('candidate_id'))
    return found


# ── 落库 ─────────────────────────────────────────────────────────────


def record_decision(
    *,
    point: str,
    branch: str,
    subject_type: str,
    subject_id: Any,
    summary: str,
    tenant=None,
    tenant_uuid=None,
    action_ref: Optional[Any] = None,
    action_type: Optional[str] = None,
    rejected_reason: Optional[str] = None,
    candidates: Optional[List[Dict[str, Any]]] = None,
    tradeoffs: Optional[List[Dict[str, Any]]] = None,
    constraints: Optional[List[str]] = None,
    input_refs: Optional[List[Dict[str, Any]]] = None,
    basis_method: str = 'rule',
    principal_type: str = 'user',
    principal_id: Any = '',
    principal_display: Optional[str] = None,
    principal_user=None,
    service_principal_id: str = 'account.service',
    is_mock: bool = False,
    mock_reason: Optional[str] = None,
    produced_at=None,
) -> Optional[str]:
    """记一次判定。

    **写不进去不掀桌**：留痕失败不能让主业务失败 —— 判定已经做完了，
    写不进去的是「记录」不是「结果」。失败只记 error 日志。

    ``point`` 必须在 ``audit.judgement_rules.RULESETS`` 里登记 —— 未登记的判定点
    **不写**（记 error 日志）：拿一个临时规则集凑出来的指纹，比没有指纹更糟。

    ``principal_user`` 是便捷入口：传了就按「这个登录用户」填操作者，
    没登录（匿名端点、网关回调）就退成服务主体。
    """
    from .judgement_rules import RULESETS, resolve_ruleset

    if point not in RULESETS:
        logger.error('未登记的判定点，拒绝落痕: point=%s branch=%s', point, branch)
        return None
    ruleset = resolve_ruleset(point)

    if principal_user is not None:
        principal_type, principal_id, principal_display = _principal_of(
            principal_user, service_principal_id,
        )

    judgement_id = str(uuid.uuid4())
    moment = produced_at or dj_timezone.now()

    if basis_method in ('rule', 'heuristic'):
        rule_ref = f'{fingerprint_of(ruleset)}#{point}/{branch}'
    else:
        # 人工判定没有规则指纹可指 —— 键始终在，值为 null。
        # 省略键还是给 null 是两种口径，各写各的必然分叉。
        rule_ref = None

    doc = {
        'judgement_id': judgement_id,
        'produced_by': {
            'principal_type': principal_type,
            'principal_id': str(principal_id or '')[:MAX_ID],
            'display_name': principal_display,
            'service_name': SERVICE_NAME if principal_type == 'service' else None,
        },
        'produced_at': moment.isoformat(),
        'basis': {
            'method': basis_method,
            'rule_ref': rule_ref,
            'input_refs': input_refs or [],
            'constraints': [_truncate(c, MAX_CONSTRAINT) for c in (constraints or [])],
        },
        'candidates': candidates or [],
        'tradeoffs': tradeoffs or [],
        'confidence': {'scale': '0-1', 'score': CONFIDENCE_SCORE},
        'outcome': {
            'selected_candidate_id': selected_candidate_id(candidates or []),
            'summary': _truncate(summary, MAX_SUMMARY),
            'action_type': action_type,
            'rejected_reason': _truncate_or_none(rejected_reason, MAX_REJECTED),
        },
        'simulation': {
            'is_mock': bool(is_mock),
            'reason': _truncate(mock_reason, '') if mock_reason else '',
        },
    }

    def _write() -> None:
        try:
            _write_row(
                doc,
                tenant=tenant,
                tenant_uuid=tenant_uuid,
                subject_type=subject_type,
                subject_id=subject_id,
                action_ref=action_ref,
                produced_at=moment,
            )
        except Exception:
            logger.exception(
                '判断留痕写入失败: point=%s branch=%s subject=%s:%s',
                point, branch, subject_type, subject_id,
            )

    # 只记已提交的操作 —— 与 audit.utils.record 同一条规矩：
    # 请求后面回滚了，审计里却留着「已成功」，那是假证据。
    transaction.on_commit(_write)
    return judgement_id


def _write_row(
    doc: Dict[str, Any],
    *,
    tenant,
    tenant_uuid,
    subject_type: str,
    subject_id: Any,
    action_ref: Optional[Any],
    produced_at,
) -> None:
    from .models import Judgement

    basis = doc.get('basis') or {}
    confidence = doc.get('confidence') or {}
    simulation = doc.get('simulation') or {}

    local_tenant_id = None
    cross_tenant_uuid = None
    if tenant is not None:
        local_tenant_id = getattr(tenant, 'pk', None)
        cross_tenant_uuid = getattr(tenant, 'tenant_uuid', None)
    if cross_tenant_uuid is None and tenant_uuid is not None:
        cross_tenant_uuid = tenant_uuid

    Judgement.objects.create(
        id=doc['judgement_id'],
        tenant_id=local_tenant_id,
        tenant_uuid=cross_tenant_uuid,
        produced_at=produced_at,
        subject_type=subject_type,
        subject_id=str(subject_id)[:MAX_ID],
        action_ref=(str(action_ref)[:MAX_ID] if action_ref not in (None, '') else None),
        basis_method=basis.get('method'),
        basis_rule_ref=basis.get('rule_ref'),
        confidence_score=Decimal(str(confidence.get('score'))),
        simulation_is_mock=bool(simulation.get('is_mock')),
        judgement=doc,
    )


# ── 内部工具 ─────────────────────────────────────────────────────────


def _principal_of(user, fallback_id: str):
    """判定操作者。没登录就退成服务主体 —— 匿名端点也有判定。"""
    if user is None or not getattr(user, 'is_authenticated', False):
        return 'service', fallback_id, None
    return 'user', user.pk, getattr(user, 'username', None)


def _truncate(value: Any, limit: int) -> str:
    text = '' if value is None else str(value)
    return text if len(text) <= limit else text[: limit - 1] + '…'


def _truncate_or_none(value: Any, limit: int) -> Optional[str]:
    if value is None:
        return None
    return _truncate(value, limit)
