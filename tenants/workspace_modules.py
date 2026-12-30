"""工作台模块目录与装配计算。

租户工作台（home.fipai.cn）的菜单 = **订阅自动装配** ⊕ **FDE 人工勾选**。
这个文件是装配语义的唯一实现处 —— 视图只调它，不自己再判一遍。

⚠️ 一期把模块目录放在 Account 是**临时方案**：08Contract 的 product-manifest
无运行时消费者，扩 schema 要动 schema + 5 个 manifest + validate.py + CI。
这与「各产品提供可嵌入模块」的长期方向有张力 —— 二期改成产品自报
（``GET /api/modules``）或从 manifest 同步。**新增/下线模块必须同时改这里**，
否则 FDE 页与客户菜单都不会知道它存在。

装配语义（改之前先想清楚，别在视图里另写一套）：

- ``available`` = 公司已开通该产品 ∩ 这个成员被授权 —— 与签 JWT 的 ``product_scopes``
  同一套口径（``fipai.products.resolve_product_access``）。订阅掉了就是不可用，
  **即使人工把它勾成 on 也不下发**（fail-closed）。
- ``enabled`` = ``available`` 且（人工 state=on，或没有人工决定且目录 default_enabled）。
  人工 state=off 一票否决。
- ``source`` 由后端算：有 state 就是 ``manual``，否则 ``auto`` —— 客户菜单上要能看出
  「这一项是系统按订阅装配的」还是「FDE 手工加的」。
- 库里**只存人工决定**（state / order / group），不存自动建议 —— 自动建议由目录
  实时算，存下来就会和目录漂移。
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from fipai.products import resolve_product_access

# key 约定：<product_scope>.<模块名>，改名等于换模块（库里的旧 key 会失效）。
MODULE_CATALOG: dict[str, dict[str, Any]] = {
    "decisionops.ops": {
        "product_scope": "decisionops",
        "group": "DecisionOps",
        "label": "运营面板",
        "icon": "gauge",
        "path": "/ops",
        "base_url": "https://ops.fipai.cn",
        "order": 10,
        "default_enabled": True,
        # 外壳用它把 iframe 里上报的路径映射回菜单项（高亮同步）。
        "match_prefixes": ["/ops"],
    },
    "agenticorcha.tasks": {
        "product_scope": "agenticorcha",
        "group": "AgenticOrcha",
        "label": "任务看板",
        "icon": "checklist",
        "path": "/tasks",
        "base_url": "https://orcha.fipai.cn",
        "order": 20,
        "default_enabled": True,
        # /tasks 下的其它页面（list / triggers / templates / :taskId）都归这个模块；
        # /tasks/reviews 是独立模块，靠外壳「取最长前缀」才不会被这里吞掉。
        "match_prefixes": ["/tasks"],
    },
    "agenticorcha.reviews": {
        "product_scope": "agenticorcha",
        "group": "AgenticOrcha",
        "label": "待我审核",
        "icon": "audit",
        "path": "/tasks/reviews",
        "base_url": "https://orcha.fipai.cn",
        "order": 21,
        "default_enabled": True,
        "match_prefixes": ["/tasks/reviews"],
    },
}

STATE_ON = "on"
STATE_OFF = "off"
VALID_STATES = (STATE_ON, STATE_OFF)


def embed_url(entry: dict[str, Any]) -> str:
    """拼 iframe 地址。认证走 .fipai.cn 的 cookie，**不往 URL 里塞 token**。"""
    path = entry["path"]
    separator = "&" if "?" in path else "?"
    return f"{entry['base_url'].rstrip('/')}{path}{separator}embed=1"


def build_items(
    subscribed_products: Iterable[str],
    product_permissions: Any,
    stored_modules: Optional[dict] = None,
) -> list[dict[str, Any]]:
    """目录全量条目（含不可用的），每条带装配结果。"""
    accessible = set(resolve_product_access(subscribed_products, product_permissions))
    stored = stored_modules or {}

    items: list[dict[str, Any]] = []
    for key, entry in MODULE_CATALOG.items():
        manual = stored.get(key) if isinstance(stored.get(key), dict) else {}
        state = manual.get("state") if manual.get("state") in VALID_STATES else None
        available = entry["product_scope"] in accessible
        if state is not None:
            enabled = available and state == STATE_ON
        else:
            enabled = available and bool(entry.get("default_enabled"))

        order = manual.get("order")
        if not isinstance(order, int) or isinstance(order, bool):
            order = entry.get("order", 100)
        group = manual.get("group")
        if not isinstance(group, str) or not group.strip():
            group = entry.get("group") or entry["product_scope"]

        items.append({
            "key": key,
            "label": entry["label"],
            "icon": entry.get("icon", ""),
            "product_scope": entry["product_scope"],
            "group": group,
            "order": order,
            "embed_url": embed_url(entry),
            "match_prefixes": list(entry.get("match_prefixes", [entry["path"]])),
            "default_enabled": bool(entry.get("default_enabled")),
            "available": available,
            "enabled": enabled,
            "source": "manual" if state is not None else "auto",
            "state": state,
            "note": manual.get("note") if isinstance(manual.get("note"), str) else "",
        })

    items.sort(key=lambda item: (item["order"], item["key"]))
    return items


def group_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 group 收拢；组序取组内最小 order，组内保持 items 的顺序。"""
    groups: dict[str, dict[str, Any]] = {}
    for item in items:
        bucket = groups.setdefault(
            item["group"], {"key": item["group"], "label": item["group"], "items": []}
        )
        bucket["items"].append(item)
    ordered = sorted(groups.values(), key=lambda g: (g["items"][0]["order"], g["key"]))
    return ordered


def validate_modules(raw: Any) -> tuple[Optional[dict], Optional[str]]:
    """写库前校验人工决定；返回 ``(normalized, error)``。

    只接受目录里存在的 key —— 未知 key 直接拒，不静默丢弃：
    FDE 勾了一个不存在的模块却提示保存成功，比报错更糟。
    """
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return None, "modules 必须是对象"

    normalized: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        if key not in MODULE_CATALOG:
            return None, f"未知模块：{key}"
        if not isinstance(value, dict):
            return None, f"{key} 的值必须是对象"

        state = value.get("state")
        if state is not None and state not in VALID_STATES:
            return None, f"{key} 的 state 只能是 on / off / null"

        order = value.get("order")
        if order is not None and (not isinstance(order, int) or isinstance(order, bool)):
            return None, f"{key} 的 order 必须是整数"

        group = value.get("group")
        if group is not None and (not isinstance(group, str) or not group.strip()):
            return None, f"{key} 的 group 必须是非空字符串"

        note = value.get("note")
        if note is not None and not isinstance(note, str):
            return None, f"{key} 的 note 必须是字符串"

        entry: dict[str, Any] = {}
        if state is not None:
            entry["state"] = state
        if order is not None:
            entry["order"] = order
        if group is not None:
            entry["group"] = group.strip()
        if note is not None:
            entry["note"] = note
        if entry:
            normalized[key] = entry

    return normalized, None
