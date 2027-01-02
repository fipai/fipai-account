"""产品可见性的单一口径。

「成员能不能用某个产品」= **公司已开通该产品** ∩ **管理员给该成员的授权**。

两个地方必须用同一套判断：
  - 签 JWT 时的 ``product_scopes``（决定用户能不能进得去产品）
  - 界面上显示的「这个成员能用哪些产品」（决定管理员看到的对不对）

口径分叉过一次：门户 Dashboard 与 Products 对同一个用户报出两个不同的月费合计
（¥198 vs ¥99），因为两边各写了一遍过滤。所以这里只留一个实现。

``product_permissions`` 的语义（**已定，不要改**）：

===================  ==========================================
值                   含义
===================  ==========================================
``{}`` / 非 dict      继承公司已开通的**全部**产品
非空                  严格白名单：只有 ``{"access": true}`` 的产品才给
===================  ==========================================

「全都不给」= 全部产品都写 ``{"access": false}``。
「只给 DataCognis」= datacognis 写 true，其余写 false。

**为什么不是拒绝列表语义**（拒绝列表 = 只有显式 false 的才不给，其余继承）：
改成拒绝列表，存量的 ``{"datacognis": {"access": false}}`` 会从「什么都不给」
变成「只不给 datacognis、其余全继承」—— 现有成员会**突然多出**别的产品权限。
白名单是现状语义，动它等于给存量成员加权限。
"""

# 与 SubscriptionPlan.PRODUCT_CHOICES 一致（测试里断言两者不漂移）。
PRODUCT_KEYS = (
    'datacognis',
    'agenticorcha',
    'decisionops',
    'businessbuilder',
    'arksense',
)


def inherits_all_products(product_permissions) -> bool:
    """这个成员是不是「跟随公司全部产品」。"""
    return not isinstance(product_permissions, dict) or not product_permissions


def resolve_product_access(subscribed_products, product_permissions):
    """返回该成员实际可访问的产品（已排序）。

    Args:
        subscribed_products: 公司已开通的产品键。
        product_permissions: 成员的授权映射，见模块文档。
    """
    products = {str(item) for item in (subscribed_products or [])}
    if inherits_all_products(product_permissions):
        return sorted(products)
    allowed = {
        product
        for product, value in product_permissions.items()
        if isinstance(value, dict) and value.get('access') is True
    }
    return sorted(products & allowed)


def normalize_product_permissions(raw, allowed_products=None):
    """校验并规整一份授权映射，写库前用。

    返回 ``(normalized, error)``；``error`` 非空时不能写库。
    形状固定为 ``{product: {"access": bool}}`` —— 显式写全，
    避免「没写 access 的那项到底算不算给」这种歧义。
    """
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return None, 'product_permissions 必须是对象'

    known = set(allowed_products) if allowed_products is not None else set(PRODUCT_KEYS)
    normalized = {}
    for product, value in raw.items():
        if not isinstance(product, str) or not product:
            return None, 'product_permissions 的产品键必须是非空字符串'
        if known and product not in known:
            return None, f'未知产品：{product}'
        if not isinstance(value, dict):
            return None, f'{product} 的权限值必须是对象'
        access = value.get('access')
        if not isinstance(access, bool):
            return None, f'{product} 的 access 必须是布尔值'
        normalized[product] = {'access': access}
    return normalized, None
