"""
Tenant Management Views
"""
import secrets
from django.utils import timezone
from django.db import transaction
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .eligibility import eligible_tenant_filters
from .models import Tenant, TenantOnboarding, TenantWorkspace
from .quota import SeatQuotaExceeded, assert_seat_available, lock_tenant_for_seats
from .permissions import TenantObjectPermission
from .serializers import (
    TenantSerializer,
    TenantCreateSerializer,
    TenantOnboardingSerializer,
    TenantWorkspaceSerializer,
)
from .workspace_modules import build_items, group_items
from accounts.models import user_display_name, user_phone
from audit.utils import record as record_audit
from fipai.products import (
    inherits_all_products,
    normalize_product_permissions,
    resolve_product_access,
)
from teams.models import TeamMember, Invitation
from teams.serializers import InvitationSerializer
from teams.services import send_invitation


def _resolve_member_phone(user):
    """成员列表要显示手机号，但手机号不在 User 上。

    口径只有一处：``accounts.models.user_phone``。这里不再自己实现一遍 ——
    散着写两份，迟早有一份漏掉某种绑定方式。
    """
    return user_phone(user)


class TenantViewSet(viewsets.ModelViewSet):
    """
    租户管理 API

    GET /api/tenants/ - 列出我的租户
    POST /api/tenants/ - 创建租户
    GET /api/tenants/{id}/ - 获取租户详情
    PUT /api/tenants/{id}/ - 更新租户
    DELETE /api/tenants/{id}/ - 软停用租户
    GET /api/tenants/{id}/members/ - 获取成员
    """
    serializer_class = TenantSerializer
    permission_classes = [IsAuthenticated, TenantObjectPermission]

    def get_queryset(self):
        # 平台管理员仅在管理操作中可定位任意租户；读取仍按活跃成员隔离。
        # workspace 也在列：FDE 不是任何租户的成员，不放行的话连租户都取不到（404）。
        if (
            self.action in {'update', 'partial_update', 'destroy', 'workspace'}
            and (self.request.user.is_staff or self.request.user.is_superuser)
        ):
            return self._with_seat_context(Tenant.objects.all().select_related('owner'))

        tenant_ids = TeamMember.objects.filter(
            user=self.request.user,
            status='active',
            **eligible_tenant_filters(),
        ).values_list('tenant_id', flat=True)
        return self._with_seat_context(
            Tenant.objects.filter(
                id__in=tenant_ids,
                **eligible_tenant_filters(prefix=""),
            ).select_related('owner')
        )

    @staticmethod
    def _with_seat_context(queryset):
        """一次把成员、待接受邀请、有效订阅抓出来。

        序列化器要算「已开通产品 / 在职成员 / 席位占用」，三样都是关联表。
        不预取的话，列 N 个租户就是 3N 次查询 —— 租户一多列表直接拖垮。
        """
        from django.db.models import Prefetch
        from subscriptions.models import Subscription
        from teams.models import Invitation, TeamMember

        return queryset.prefetch_related(
            Prefetch(
                'members',
                queryset=TeamMember.objects.filter(status='active'),
                to_attr='active_members',
            ),
            Prefetch(
                'invitations',
                queryset=Invitation.objects.filter(
                    status='pending',
                    expires_at__gt=timezone.now(),
                ),
                to_attr='pending_invitations',
            ),
            Prefetch(
                'subscriptions',
                queryset=Subscription.objects.filter(
                    status='active',
                    end_date__gt=timezone.now(),
                ).select_related('plan'),
                to_attr='active_subscriptions',
            ),
        )

    def create(self, request, *args, **kwargs):
        serializer = TenantCreateSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        tenant = serializer.save()
        record_audit(
            'tenant_create',
            request,
            tenant=tenant,
            resource_type='Tenant',
            resource_id=tenant.pk,
            details={'tenant_name': tenant.name},
        )
        return Response(
            TenantSerializer(tenant, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=['get'])
    def members(self, request, pk=None):
        """获取租户成员列表"""
        from subscriptions.models import Subscription

        tenant = self.get_object()
        memberships = TeamMember.objects.filter(
            tenant=tenant,
            status='active',
        ).select_related('user__profile')
        # 公司已开通的产品只查一次 —— 逐个成员各查一遍是 N+1。
        subscribed_products = list(
            Subscription.objects.filter(
                tenant_id=tenant.id,
                status='active',
                end_date__gt=timezone.now(),
            ).values_list('plan__product', flat=True)
        )
        data = []
        for m in memberships:
            data.append({
                # id 是成员关系的 pk —— 移除成员走 /api/teams/members/{id}/remove/，
                # 认的是它而不是 user_id。
                'id': m.id,
                'user_id': m.user_id,
                'email': m.user.email if m.user else '',
                # 姓名取展示名（档案显示名 → 姓名 → 用户名）。
                # 原来只取 first_name，没填姓名的成员那一列永远是 '-'。
                'name': user_display_name(m.user),
                'phone': _resolve_member_phone(m.user),
                'role': m.role,
                # 门户「团队管理」有「状态」列，少这个字段那列就永远空白。
                'status': m.status,
                'product_permissions': m.product_permissions,
                # 这个成员**实际**能用哪些产品 = 公司已开通 ∩ 给他授权。
                # 权限判定只有一处（fipai/products.py），与签 JWT 时同一套，
                # 界面不会和用户实际能进的产品对不上。
                'accessible_products': resolve_product_access(
                    subscribed_products, m.product_permissions
                ),
                # True = 跟随公司全部产品（product_permissions 为空）。
                'inherits_products': inherits_all_products(m.product_permissions),
                'joined_at': m.joined_at,
            })
        return Response(data)

    def destroy(self, request, *args, **kwargs):
        """可恢复地停用租户，保留其成员和关联数据。"""
        tenant = self.get_object()
        tenant.status = 'cancelled'
        tenant.is_active = False
        tenant.save(update_fields=['status', 'is_active', 'updated_at'])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['get', 'post'], url_path='onboarding')
    def onboarding(self, request, pk=None):
        """公司接入 AI 自运行的接入记录。

        GET  返回当前记录（还没接入过时是 null）；
        POST 写入或覆盖 —— 只有 owner / admin 能改。
        """
        tenant = self.get_object()

        if request.method == 'GET':
            record = getattr(tenant, 'onboarding', None)
            if record is None:
                return Response(None)
            return Response(TenantOnboardingSerializer(record).data)

        serializer = TenantOnboardingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        record, _ = TenantOnboarding.objects.update_or_create(
            tenant=tenant,
            defaults=serializer.validated_data,
        )
        return Response(TenantOnboardingSerializer(record).data)

    # ---------------------------------------------------------------- 工作台装配

    @staticmethod
    def _subscribed_products(tenant):
        from subscriptions.models import Subscription

        return list(
            Subscription.objects.filter(
                tenant_id=tenant.id,
                status='active',
                end_date__gt=timezone.now(),
            ).values_list('plan__product', flat=True)
        )

    def _workspace_payload(self, tenant, request):
        """菜单树 + 全量目录。装配语义全在 ``tenants.workspace_modules``。"""
        record = TenantWorkspace.objects.filter(tenant=tenant).first()
        stored = record.modules if record else {}

        # 平台侧（FDE）按公司订阅看全量目录；租户成员按自己的授权看。
        permissions = None
        if not (request.user.is_staff or request.user.is_superuser):
            membership = TeamMember.objects.filter(
                tenant=tenant, user=request.user, status='active',
            ).first()
            permissions = membership.product_permissions if membership else None

        items = build_items(self._subscribed_products(tenant), permissions, stored)
        enabled_items = [item for item in items if item['enabled']]

        return {
            'tenant_id': tenant.id,
            'tenant_uuid': str(tenant.tenant_uuid),
            'layout_version': record.layout_version if record else 0,
            'can_edit': self._can_edit_workspace(request, tenant),
            'groups': group_items(enabled_items),
            'catalog': items,
        }

    @staticmethod
    def _can_edit_workspace(request, tenant):
        if request.user.is_staff or request.user.is_superuser:
            return True
        return TeamMember.objects.filter(
            tenant=tenant,
            user=request.user,
            status='active',
            role__in=['owner', 'admin'],
        ).exists()

    @action(detail=True, methods=['get', 'post'], url_path='workspace')
    def workspace(self, request, pk=None):
        """租户工作台的菜单装配。

        GET  成员看菜单（只下发 enabled 的），FDE 看全量 catalog。
        POST 写入人工决定 —— owner/admin 或平台侧；带 ``layout_version`` 做乐观锁。
        """
        tenant = self.get_object()

        if request.method == 'GET':
            return Response(self._workspace_payload(tenant, request))

        serializer = TenantWorkspaceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        record = TenantWorkspace.objects.filter(tenant=tenant).first()
        current_version = record.layout_version if record else 0
        submitted_version = validated.get('layout_version')
        if submitted_version is not None and submitted_version != current_version:
            return Response(
                {
                    'error': '装配配置已被他人修改，请刷新后重试',
                    'layout_version': current_version,
                },
                status=status.HTTP_409_CONFLICT,
            )

        modules = validated.get('modules') or {}
        with transaction.atomic():
            record, _ = TenantWorkspace.objects.update_or_create(
                tenant=tenant,
                defaults={
                    'modules': modules,
                    'layout_version': current_version + 1,
                    'updated_by': request.user,
                },
            )

        record_audit(
            'workspace_layout_update',
            request,
            tenant=tenant,
            resource_type='TenantWorkspace',
            resource_id=record.pk,
            details={
                'layout_version': record.layout_version,
                'modules': modules,
            },
        )
        return Response(self._workspace_payload(tenant, request))

    @action(detail=False, methods=['get'], url_path='workspace-tenants')
    def workspace_tenants(self, request):
        """FDE 装配页的租户清单 —— 只有平台侧能看。"""
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': '仅平台侧可访问'}, status=status.HTTP_403_FORBIDDEN)

        tenants = Tenant.objects.all().order_by('id')
        return Response([
            {
                'id': tenant.id,
                'tenant_uuid': str(tenant.tenant_uuid),
                'name': tenant.name,
                'slug': tenant.slug,
                'status': tenant.status,
                'is_active': tenant.is_active,
                'subscribed_products': sorted(set(self._subscribed_products(tenant))),
            }
            for tenant in tenants
        ])

    @action(detail=True, methods=['post'])
    def invite(self, request, pk=None):
        """
        邀请成员: POST /api/tenants/{id}/invite/
        Body: { "email": "xxx", "role": "member" }
        """
        tenant = self.get_object()

        # 检查权限：只有 owner 或 admin 可以邀请
        try:
            membership = TeamMember.objects.get(
                tenant=tenant,
                user=request.user,
                status='active',
                role__in=['owner', 'admin'],
                **eligible_tenant_filters(),
            )
        except TeamMember.DoesNotExist:
            return Response({'error': '无权限邀请成员'}, status=status.HTTP_403_FORBIDDEN)

        email = request.data.get('email')
        phone = request.data.get('phone')
        role = request.data.get('role', 'member')

        valid_roles = {choice[0] for choice in TeamMember.ROLE_CHOICES}
        if role not in valid_roles:
            return Response({'error': '无效角色'}, status=status.HTTP_400_BAD_REQUEST)
        if role == 'owner' and membership.role != 'owner':
            return Response({'error': '管理员不能授予所有者角色'}, status=status.HTTP_403_FORBIDDEN)

        if not email and not phone:
            return Response({'error': 'email 或 phone 至少填写一项'}, status=status.HTTP_400_BAD_REQUEST)

        # 邀请时就能定这个人的产品权限。
        # 原来这里写死 product_permissions={}（= 加入即拥有公司全部产品），
        # 管理员没有任何办法表达「这个人先不要用 DataCognis」。
        permissions, permission_error = normalize_product_permissions(
            request.data.get('product_permissions')
        )
        if permission_error:
            return Response({'error': permission_error}, status=status.HTTP_400_BAD_REQUEST)

        # 检查是否已是成员
        from django.contrib.auth import get_user_model
        User = get_user_model()
        existing_user = None

        if email:
            existing_user = User.objects.filter(email__iexact=email).first()
        elif phone:
            existing_user = User.objects.filter(username=phone).first()

        # 只认在职成员：被移除过的人应该能被重新邀请回来。
        if existing_user and TeamMember.objects.filter(
            tenant=tenant, user=existing_user, status='active'
        ).exists():
            return Response({'error': '用户已是成员'}, status=status.HTTP_400_BAD_REQUEST)

        # 席位满了就明说，不要默默超编。
        with transaction.atomic():
            locked_tenant = lock_tenant_for_seats(tenant)
            try:
                assert_seat_available(
                    locked_tenant,
                    requester=request.user,
                    action_type='invitation.create',
                )
            except SeatQuotaExceeded as exc:
                return Response({'error': exc.message}, status=status.HTTP_400_BAD_REQUEST)

            # 创建邀请 - 使用安全的随机码
            code = secrets.token_urlsafe(32)
            invitation = Invitation.objects.create(
                tenant=tenant,
                email=email,
                phone=phone,
                role=role,
                product_permissions=permissions,
                invited_by=request.user,
                code=code,
                expires_at=timezone.now() + timezone.timedelta(days=7)
            )

        # 真正把邀请发出去，并把投递结果如实回给调用方。
        # 少了这一步的话，邀请链接只有建邀请的人自己能猜到，收件人永远收不到通知。
        delivery = send_invitation(invitation)

        record_audit(
            'team_invite',
            request,
            tenant=invitation.tenant,
            resource_type='Invitation',
            resource_id=invitation.pk,
            details={
                'invited_email': email or '',
                'invited_phone': phone or '',
                'role': role,
                'via': 'tenant_invite',
                'delivery': delivery,
                'product_permissions': permissions,
            },
        )

        data = InvitationSerializer(invitation).data
        data['delivery'] = delivery
        return Response(data, status=status.HTTP_201_CREATED)
