"""
Teams API Views
"""
import secrets
from django.utils import timezone
from django.db import transaction
from rest_framework import viewsets, status, generics
from rest_framework.decorators import action
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny

from accounts.authentication import CookieOrHeaderJWTAuthentication
from accounts.models import user_display_name, user_phone
from audit.utils import record as record_audit
from fipai.products import PRODUCT_KEYS, normalize_product_permissions
from tenants.eligibility import eligible_tenant_filters, is_tenant_eligible
from tenants.quota import (
    SeatQuotaExceeded,
    assert_seat_available,
    lock_tenant_for_seats,
)
from .models import TeamMember, Invitation
from .invitations import (
    InvitationJoinError,
    assert_invitation_joinable,
    bind_invitation_member,
)
from .serializers import (
    TeamMemberSerializer,
    TeamMemberCreateSerializer,
    InvitationSerializer,
    InvitationCreateSerializer,
)
from .services import send_invitation, upsert_membership


class TeamMemberViewSet(viewsets.ModelViewSet):
    """团队成员管理。敏感变更只允许通过显式 action。"""
    serializer_class = TeamMemberSerializer
    permission_classes = [IsAuthenticated]
    # 浏览器端拿不到 HttpOnly cookie 里的 token 内容,只能靠 cookie 本身认证。
    authentication_classes = [CookieOrHeaderJWTAuthentication]
    role_rank = {'viewer': 0, 'member': 1, 'admin': 2, 'owner': 3}

    @staticmethod
    def _is_platform_admin(user):
        return bool(user.is_staff or user.is_superuser)

    def _requester_membership(self, request, tenant_id):
        """每次写操作都从数据库重新确认请求者在目标租户的有效管理员身份。"""
        if self._is_platform_admin(request.user):
            return None
        return TeamMember.objects.filter(
            tenant_id=tenant_id,
            user=request.user,
            status='active',
            role__in=['owner', 'admin'],
            **eligible_tenant_filters(),
        ).first()

    def _has_management_access(self, request, requester_membership):
        return self._is_platform_admin(request.user) or requester_membership is not None

    def get_queryset(self):
        # 只列在职成员：被移除的人（软删除）不该继续出现在成员列表里，
        # 也不该还能被改角色或改产品权限。
        queryset = TeamMember.objects.select_related('tenant', 'user').filter(status='active')
        if self._is_platform_admin(self.request.user):
            return queryset

        tenant_ids = TeamMember.objects.filter(
            user=self.request.user,
            status='active',
            **eligible_tenant_filters(),
        ).values_list('tenant_id', flat=True)
        return queryset.filter(
            tenant_id__in=tenant_ids,
            **eligible_tenant_filters(),
        )

    def list(self, request, *args, **kwargs):
        if not self._is_platform_admin(request.user):
            has_historical_membership = TeamMember.objects.filter(
                user=request.user,
                status='active',
            ).exists()
            has_eligible_membership = TeamMember.objects.filter(
                user=request.user,
                status='active',
                **eligible_tenant_filters(),
            ).exists()
            if has_historical_membership and not has_eligible_membership:
                return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
        return super().list(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def partial_update(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def create(self, request, *args, **kwargs):
        """添加团队成员"""
        serializer = TeamMemberCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        tenant_id = serializer.validated_data['tenant_id']
        user_email = serializer.validated_data.get('email')
        role = serializer.validated_data.get('role', 'member')
        product_permissions, permission_error = normalize_product_permissions(
            serializer.validated_data.get('product_permissions')
        )
        if permission_error:
            return Response({'error': permission_error}, status=status.HTTP_400_BAD_REQUEST)

        try:
            requester_membership = TeamMember.objects.get(
                tenant_id=tenant_id,
                user=request.user,
                status='active',
                role__in=['owner', 'admin'],
                **eligible_tenant_filters(),
            )
        except TeamMember.DoesNotExist:
            return Response({'error': '无权限添加成员'}, status=status.HTTP_403_FORBIDDEN)

        if role == 'owner' and requester_membership.role != 'owner':
            return Response({'error': '管理员不能授予所有者角色'}, status=status.HTTP_403_FORBIDDEN)

        from django.contrib.auth import get_user_model
        User = get_user_model()

        try:
            user = User.objects.get(email=user_email)
        except User.DoesNotExist:
            return Response({'error': '用户不存在'}, status=status.HTTP_404_NOT_FOUND)

        # 只认在职成员：被移除过的人应该能被重新加回来。
        if TeamMember.objects.filter(tenant_id=tenant_id, user=user, status='active').exists():
            return Response({'error': '用户已是成员'}, status=status.HTTP_400_BAD_REQUEST)

        # 席位满了就明说 —— 默默超编等于收了钱不认账。
        # 锁住租户行，保证并发加人不会两个人都挤进来。
        with transaction.atomic():
            locked_tenant = lock_tenant_for_seats(requester_membership.tenant)
            try:
                assert_seat_available(
                    locked_tenant,
                    requester=request.user,
                    action_type='team_member.create',
                )
            except SeatQuotaExceeded as exc:
                return Response({'error': exc.message}, status=status.HTTP_400_BAD_REQUEST)

            member = upsert_membership(
                requester_membership.tenant,
                user,
                role=role,
                product_permissions=product_permissions,
                invited_by=request.user,
            )
        record_audit(
            'team_invite',
            request,
            tenant=member.tenant,
            resource_type='TeamMember',
            resource_id=member.pk,
            details={
                'added_user_id': user.id,
                'added_user_email': user.email,
                'role': role,
                'via': 'direct_add',
            },
        )
        return Response(TeamMemberSerializer(member).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['put'])
    def update_role(self, request, pk=None):
        """更新成员角色，并保护 owner 边界。"""
        visible_member = self.get_object()
        new_role = request.data.get('role')
        if new_role not in self.role_rank:
            self._record_role_decision(
                request, visible_member, new_role, 'REJECT_INVALID_ROLE',
                rejected_reason='无效角色', requester_role='未校验（角色非法）',
            )
            return Response({'error': '无效角色'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            member = TeamMember.objects.select_for_update().get(pk=visible_member.pk)
            requester_membership = self._requester_membership(request, member.tenant_id)
            if not self._has_management_access(request, requester_membership):
                self._record_role_decision(
                    request, member, new_role, 'REJECT_NO_PERMISSION',
                    rejected_reason='无权限修改角色',
                    requester_role=self._requester_role_label(request, requester_membership),
                )
                return Response({'error': '无权限修改角色'}, status=status.HTTP_403_FORBIDDEN)

            if (
                requester_membership is not None
                and requester_membership.role == 'admin'
                and member.role == 'owner'
            ):
                self._record_role_decision(
                    request, member, new_role, 'REJECT_ADMIN_MODIFIES_OWNER',
                    rejected_reason='管理员不能修改所有者',
                    requester_role=self._requester_role_label(request, requester_membership),
                )
                return Response({'error': '管理员不能修改所有者'}, status=status.HTTP_403_FORBIDDEN)

            if (
                member.user_id == request.user.id
                and self.role_rank[new_role] > self.role_rank[member.role]
            ):
                self._record_role_decision(
                    request, member, new_role, 'REJECT_SELF_PROMOTION',
                    rejected_reason='无法自我提升权限',
                    requester_role=self._requester_role_label(request, requester_membership),
                )
                return Response({'error': '无法自我提升权限'}, status=status.HTTP_403_FORBIDDEN)

            if (
                requester_membership is not None
                and requester_membership.role == 'admin'
                and new_role == 'owner'
            ):
                self._record_role_decision(
                    request, member, new_role, 'REJECT_ADMIN_GRANTS_OWNER',
                    rejected_reason='管理员不能授予所有者角色',
                    requester_role=self._requester_role_label(request, requester_membership),
                )
                return Response({'error': '管理员不能授予所有者角色'}, status=status.HTTP_403_FORBIDDEN)

            if member.role == 'owner' and new_role != 'owner' and member.status == 'active':
                active_owner_count = TeamMember.objects.select_for_update().filter(
                    tenant_id=member.tenant_id,
                    role='owner',
                    status='active',
                ).count()
                if active_owner_count <= 1:
                    self._record_role_decision(
                        request, member, new_role, 'REJECT_LAST_OWNER',
                        rejected_reason='至少需要保留一个所有者',
                        requester_role=self._requester_role_label(request, requester_membership),
                    )
                    return Response({'error': '至少需要保留一个所有者'}, status=status.HTTP_400_BAD_REQUEST)

            previous_role = member.role
            member.role = new_role
            member.save(update_fields=['role'])

            self._record_role_decision(
                request, member, new_role, 'ALLOW',
                previous_role=previous_role,
                requester_role=self._requester_role_label(request, requester_membership),
            )

        return Response(TeamMemberSerializer(member).data)

    def _record_role_decision(
        self, request, member, new_role, branch, *, rejected_reason=None,
        previous_role=None, requester_role='未知',
    ):
        """角色变更判定的留痕。

        候选池是四个角色 —— 一个成员只能占一个角色，改完以后其余三个
        对这个成员就都被排除了，所以「被排除的角色」是实质内容，不是凑数。
        """
        from audit.judgement import candidate, record_decision, tradeoff

        selected = new_role if branch == 'ALLOW' else None
        candidates = [
            candidate(role, role, selected=(role == selected))
            for role in self.role_rank
        ]
        tradeoffs = []
        if selected is not None:
            tradeoffs.append(tradeoff(
                dimension='target_role',
                preferred=selected,
                rejected=[role for role in self.role_rank if role != selected],
                rationale='一个成员只能有一个角色；本次把目标角色定为该角色，其余角色对这个成员被排除',
            ))

        record_decision(
            point='member_role_update',
            branch=branch,
            subject_type='team_member',
            subject_id=member.pk,
            tenant=getattr(member, 'tenant', None),
            action_ref=f'team_member:{member.pk}',
            action_type='team_member.update_role',
            summary=(
                f'成员 {member.user_id} 的角色从 {previous_role or member.role} 改为 {selected}'
                if selected is not None
                else f'成员 {member.user_id} 的角色不能改为 {new_role}：{rejected_reason}'
            ),
            rejected_reason=rejected_reason,
            candidates=candidates,
            tradeoffs=tradeoffs,
            constraints=[
                f'请求者角色 {requester_role}',
                f'目标成员当前角色 {member.role}',
                f'角色等级 {self.role_rank}',
            ],
            principal_user=request.user,
        )

    def _requester_role_label(self, request, requester_membership):
        """请求者在目标租户里的角色（不是管理员就如实说不是管理员）。"""
        if self._is_platform_admin(request.user):
            return '平台管理员'
        if requester_membership is None:
            return '非在职管理员'
        return requester_membership.role

    @action(detail=True, methods=['put'])
    def update_permissions(self, request, pk=None):
        """更新成员产品权限。请求者权限始终按目标租户重新查询。"""
        visible_member = self.get_object()

        with transaction.atomic():
            member = TeamMember.objects.select_for_update().get(pk=visible_member.pk)
            requester_membership = self._requester_membership(request, member.tenant_id)
            if not self._has_management_access(request, requester_membership):
                self._record_permission_decision(
                    request, member, {}, 'REJECT_NO_PERMISSION',
                    rejected_reason='无权限修改权限',
                    requester_role=self._requester_role_label(request, requester_membership),
                )
                return Response({'error': '无权限修改权限'}, status=status.HTTP_403_FORBIDDEN)
            if (
                requester_membership is not None
                and requester_membership.role == 'admin'
                and member.role == 'owner'
            ):
                self._record_permission_decision(
                    request, member, {}, 'REJECT_ADMIN_MODIFIES_OWNER',
                    rejected_reason='管理员不能修改所有者权限',
                    requester_role=self._requester_role_label(request, requester_membership),
                )
                return Response({'error': '管理员不能修改所有者权限'}, status=status.HTTP_403_FORBIDDEN)
            if member.user_id == request.user.id:
                self._record_permission_decision(
                    request, member, {}, 'REJECT_SELF_MODIFICATION',
                    rejected_reason='无法修改自己的产品权限',
                    requester_role=self._requester_role_label(request, requester_membership),
                )
                return Response({'error': '无法修改自己的产品权限'}, status=status.HTTP_403_FORBIDDEN)

            product_permissions, permission_error = normalize_product_permissions(
                request.data.get('product_permissions')
            )
            if permission_error:
                self._record_permission_decision(
                    request, member, {}, 'REJECT_INVALID_PERMISSIONS',
                    rejected_reason=permission_error,
                    requester_role=self._requester_role_label(request, requester_membership),
                )
                return Response({'error': permission_error}, status=status.HTTP_400_BAD_REQUEST)
            before = member.product_permissions
            member.product_permissions = product_permissions
            member.save(update_fields=['product_permissions'])

            self._record_permission_decision(
                request, member, product_permissions, 'ALLOW',
                before=before,
                requester_role=self._requester_role_label(request, requester_membership),
            )

        # 改权限是实打实的授权变更，必须留痕 —— 原来这个 action 什么都不写。
        record_audit(
            'team_update_permissions',
            request,
            tenant=member.tenant,
            resource_type='TeamMember',
            resource_id=member.pk,
            details={
                'target_user_id': member.user_id,
                'before': before,
                'after': product_permissions,
            },
        )
        return Response(TeamMemberSerializer(member).data)

    def _record_permission_decision(
        self, request, member, product_permissions, branch, *, rejected_reason=None,
        before=None, requester_role='未知',
    ):
        """产品授权判定的留痕。

        这是**人工判定**：管理员显式授权，依据就是这次授权本身，
        没有规则指纹可指 —— ``basis.rule_ref`` 留 null（键在，值为空）。

        候选池是四个已知产品，被显式授予的是被选中的那些；
        继承模式（授权为空）下没有显式授予任何产品，选中集合为空。
        """
        from audit.judgement import candidate, record_decision, tradeoff

        granted = [
            product for product in PRODUCT_KEYS
            if isinstance(product_permissions.get(product), dict)
            and product_permissions[product].get('access') is True
        ]
        inherits = not product_permissions

        candidates = [
            candidate(product, product, selected=(product in granted))
            for product in PRODUCT_KEYS
        ]
        tradeoffs = []
        if branch == 'ALLOW':
            if inherits:
                tradeoffs.append(tradeoff(
                    dimension='permission_mode',
                    preferred='继承公司全部产品',
                    rejected=[],
                    rationale='授权映射为空 = 跟随公司已开通的全部产品，不逐个点名',
                ))
            else:
                tradeoffs.append(tradeoff(
                    dimension='permission_mode',
                    preferred=('白名单授予：' + '、'.join(granted) if granted else '白名单但一个产品都没给'),
                    rejected=[p for p in PRODUCT_KEYS if p not in granted],
                    rationale='非空授权映射 = 严格白名单，未点名或 access=false 的产品一律不给',
                ))

        record_decision(
            point='member_product_permission_update',
            branch=branch,
            subject_type='team_member',
            subject_id=member.pk,
            tenant=getattr(member, 'tenant', None),
            action_ref=f'team_member:{member.pk}',
            action_type='team_member.update_permissions',
            summary=(
                f'成员 {member.user_id} 的产品授权改为 '
                f'{"继承公司全部产品" if inherits else "白名单：" + ("、".join(granted) or "（无）")}'
                if branch == 'ALLOW'
                else f'成员 {member.user_id} 的产品授权不能修改：{rejected_reason}'
            ),
            rejected_reason=rejected_reason,
            candidates=candidates,
            tradeoffs=tradeoffs,
            constraints=[
                f'请求者角色 {requester_role}',
                f'改前授权 {before if before is not None else "（未读取）"}',
                f'产品白名单 {list(PRODUCT_KEYS)}',
            ],
            basis_method='manual',
            principal_user=request.user,
        )

    @action(detail=True, methods=['post'])
    def remove(self, request, pk=None):
        """移除成员（软删除）；owner 必须先通过角色 action 完成安全交接。"""
        visible_member = self.get_object()

        with transaction.atomic():
            member = TeamMember.objects.select_for_update().get(pk=visible_member.pk)
            requester_membership = self._requester_membership(request, member.tenant_id)
            if not self._has_management_access(request, requester_membership):
                return Response({'error': '无权限移除成员'}, status=status.HTTP_403_FORBIDDEN)
            if member.role == 'owner':
                return Response({'error': '无法移除所有者'}, status=status.HTTP_400_BAD_REQUEST)

            member.status = 'disabled'
            member.save(update_fields=['status'])

        record_audit(
            'team_remove',
            request,
            tenant=member.tenant,
            resource_type='TeamMember',
            resource_id=member.pk,
            details={
                'removed_user_id': member.user_id,
                'removed_user_email': member.user.email,
                'role': member.role,
            },
        )
        return Response({'message': '成员已移除'})


class InvitationViewSet(viewsets.ModelViewSet):
    """邀请管理。邀请状态只能通过 accept/cancel 显式 action 改变。"""
    serializer_class = InvitationSerializer
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def update(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def partial_update(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def get_queryset(self):
        queryset = Invitation.objects.select_related('tenant', 'invited_by')
        if self.request.user.is_staff or self.request.user.is_superuser:
            return queryset
        return queryset.filter(
            tenant__members__user=self.request.user,
            tenant__members__status='active',
            **eligible_tenant_filters(),
        ).distinct()

    def create(self, request, *args, **kwargs):
        """发送邀请"""
        serializer = InvitationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        tenant_id = serializer.validated_data['tenant_id']
        email = serializer.validated_data.get('email')
        phone = serializer.validated_data.get('phone')
        role = serializer.validated_data.get('role', 'member')
        product_permissions = serializer.validated_data.get('product_permissions', {})

        # 检查权限
        try:
            membership = TeamMember.objects.get(
                tenant_id=tenant_id,
                user=request.user,
                status='active',
                role__in=['owner', 'admin'],
                **eligible_tenant_filters(),
            )
        except TeamMember.DoesNotExist:
            return Response({'error': '无权限邀请成员'}, status=status.HTTP_403_FORBIDDEN)

        if role == 'owner' and membership.role != 'owner':
            return Response({'error': '管理员不能授予所有者角色'}, status=status.HTTP_403_FORBIDDEN)

        # 检查是否已是成员（通过 email 或 phone）
        from django.contrib.auth import get_user_model
        User = get_user_model()
        existing_user = None

        if email:
            existing_user = User.objects.filter(email=email).first()
        elif phone:
            existing_user = User.objects.filter(username=phone).first()

        if existing_user and TeamMember.objects.filter(
            tenant_id=tenant_id, user=existing_user, status='active'
        ).exists():
            return Response({'error': '用户已是成员'}, status=status.HTTP_400_BAD_REQUEST)

        # 邀请也占席 —— 否则可以连发一堆邀请，等人接受了再超编。
        with transaction.atomic():
            locked_tenant = lock_tenant_for_seats(membership.tenant)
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
                tenant_id=tenant_id,
                email=email,
                phone=phone,
                role=role,
                product_permissions=product_permissions,
                invited_by=request.user,
                code=code,
                expires_at=timezone.now() + timezone.timedelta(days=7)
            )

        # Phase 9 — 实际发送邀请通知（失败不影响创建）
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
                'via': 'invitation',
                'delivery': delivery,
            },
        )

        data = InvitationSerializer(invitation).data
        data['delivery'] = delivery
        return Response(data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'], url_path='accept')
    def accept_invitation(self, request):
        """接受仍由有效 owner/admin 背书的有效租户邀请。"""
        code = request.data.get('code')
        if not code:
            return Response({'error': 'code is required'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            try:
                invitation = (
                    Invitation.objects.select_for_update()
                    .select_related('tenant', 'invited_by')
                    .get(code=code)
                )
            except Invitation.DoesNotExist:
                return Response({'error': '邀请不存在或已失效'}, status=status.HTTP_404_NOT_FOUND)

            try:
                assert_invitation_joinable(
                    invitation,
                    email=request.user.email,
                    phone=user_phone(request.user),
                    user=request.user,
                )
            except InvitationJoinError as exc:
                return Response({'error': exc.message}, status=exc.status_code)

            # 邀请发出之后公司又加满了人 —— 这时不能硬把人塞进来。
            # 这张邀请自己占的席不算两次。
            locked_tenant = lock_tenant_for_seats(invitation.tenant)
            try:
                assert_seat_available(
                    locked_tenant,
                    exclude_invitation=invitation,
                    requester=request.user,
                    action_type='team_member.accept_invitation',
                )
            except SeatQuotaExceeded as exc:
                return Response({'error': exc.message}, status=status.HTTP_400_BAD_REQUEST)

            member = bind_invitation_member(invitation, request.user)

        record_audit(
            'team_accept',
            request,
            tenant=invitation.tenant,
            resource_type='TeamMember',
            resource_id=member.pk,
            details={
                'invitation_id': invitation.pk,
                'role': member.role,
                'invited_by_id': invitation.invited_by_id,
            },
        )

        return Response({
            'message': '成功加入租户',
            'tenant_id': invitation.tenant_id,
            'tenant_name': invitation.tenant.name,
            'role': member.role,
        })

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """原子取消 pending 邀请，并复核当前管理权限。"""
        visible_invitation = self.get_object()

        with transaction.atomic():
            invitation = (
                Invitation.objects.select_for_update()
                .select_related('tenant', 'invited_by')
                .get(pk=visible_invitation.pk)
            )
            if invitation.status != 'pending':
                return Response({'error': '仅可取消待接受邀请'}, status=status.HTTP_400_BAD_REQUEST)
            if not is_tenant_eligible(invitation.tenant):
                return Response({'error': '租户不可用'}, status=status.HTTP_400_BAD_REQUEST)

            is_platform_admin = request.user.is_staff or request.user.is_superuser
            inviter_still_manages = (
                invitation.invited_by_id == request.user.id
                and TeamMember.objects.select_for_update().filter(
                    tenant=invitation.tenant,
                    user=request.user,
                    status='active',
                    role__in=['owner', 'admin'],
                    **eligible_tenant_filters(),
                ).exists()
            )
            if not (is_platform_admin or inviter_still_manages):
                return Response({'error': '无权限取消邀请'}, status=status.HTTP_403_FORBIDDEN)

            invitation.status = 'cancelled'
            invitation.save(update_fields=['status'])

        return Response({'message': '邀请已取消'})


class InvitationPreviewView(generics.GenericAPIView):
    """GET /api/teams/invitations/<code>/preview/

    无需登录,任何人拿到邀请码可预览基本信息。前端 /invite/:code 落地页用。
    """
    permission_classes = [AllowAny]

    def get(self, request, code):
        try:
            inv = (
                Invitation.objects.select_related('tenant', 'invited_by')
                .get(code=code)
            )
        except Invitation.DoesNotExist:
            return Response({'error': '邀请码无效'}, status=status.HTTP_404_NOT_FOUND)

        if inv.expires_at < timezone.now():
            return Response({'error': '邀请码已过期'}, status=status.HTTP_410_GONE)

        inviter = inv.invited_by
        inviter_name = user_display_name(inviter)

        return Response({
            'code': inv.code,
            'tenant_name': inv.tenant.name,
            'inviter_name': inviter_name,
            'role': inv.role,
            'status': inv.status,
            'expires_at': inv.expires_at.isoformat(),
        })
