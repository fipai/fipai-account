"""Object-level permissions for tenant management."""
from rest_framework.permissions import BasePermission

from teams.models import TeamMember


class TenantObjectPermission(BasePermission):
    """Re-check tenant access at object level for every detail action."""

    member_actions = {"retrieve", "members", "invite"}
    admin_actions = {"update", "partial_update"}
    onboarding_actions = {"onboarding"}
    workspace_actions = {"workspace"}

    @staticmethod
    def _is_platform_admin(user):
        return bool(user and user.is_authenticated and (user.is_staff or user.is_superuser))

    @staticmethod
    def _has_active_role(user, tenant, roles=None):
        memberships = TeamMember.objects.filter(
            tenant=tenant,
            user=user,
            status="active",
        )
        if roles is not None:
            memberships = memberships.filter(role__in=roles)
        return memberships.exists()

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        action = getattr(view, "action", None)

        if action in self.workspace_actions:
            # 读：菜单是每个成员都要看的（决定他进不进得去某个模块）。
            # 写：装配是管理决策 —— 租户 owner/admin，或平台侧（FDE 走 is_staff）。
            if request.method == 'GET':
                return self._is_platform_admin(request.user) or self._has_active_role(
                    request.user, obj
                )
            return self._is_platform_admin(request.user) or self._has_active_role(
                request.user, obj, {"owner", "admin"}
            )

        if action in self.onboarding_actions:
            # 读：公司怎么接入 AI 自运行，成员也该知道（与租户详情里的 onboarding 一致）。
            # 写：人机分工是管理决策，只有 owner / admin 能改。
            if request.method == 'GET':
                return self._has_active_role(request.user, obj)
            return self._is_platform_admin(request.user) or self._has_active_role(
                request.user, obj, {"owner", "admin"}
            )

        if action in self.admin_actions:
            return self._is_platform_admin(request.user) or self._has_active_role(
                request.user, obj, {"owner"}
            )

        if action == "destroy":
            return self._is_platform_admin(request.user) or self._has_active_role(
                request.user, obj, {"owner"}
            )

        if action in self.member_actions:
            return self._has_active_role(request.user, obj)

        return False
