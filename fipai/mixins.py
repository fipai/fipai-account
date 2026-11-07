"""ViewSet 通用基类。"""
from rest_framework.exceptions import MethodNotAllowed


class WriteProtectedViewSet:
    """禁止 update / partial_update / destroy 的 ModelViewSet 基类。

    ModelViewSet 默认就开放这三个写路由，序列化器里没标 read_only 的字段
    直接可写 —— 于是发票金额、订阅的租户指针、支付金额都能被普通登录用户
    改掉。发票金额改小就是实打实的资损；订阅的 tenant 改指向别的租户，
    等于把别人的产品权限挂到自己名下，或者把对方的订阅摘走。

    业务确实要改某个字段时，走专门的 action（那里会自己判权限），
    不要靠通用写路由。
    """

    def update(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def partial_update(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)
