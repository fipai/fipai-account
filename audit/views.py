"""
Audit Log Views
"""
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django.db.models import Q
from django.http import Http404

from .models import AuditLog
from .serializers import AuditLogSerializer
from fipai.tenancy import managed_tenant_ids


def visible_audit_logs(user):
    """审计日志的可见范围 —— **列表与详情共用这一份口径**。

    审计日志里有别人的 IP、User-Agent 和操作细节 ——
    整个租户的审计只有 owner/admin 和平台运营能看。
    每个人自己的操作记录谁都看得到。
    """
    return AuditLog.objects.filter(
        Q(tenant_id__in=managed_tenant_ids(user)) | Q(user=user)
    ).distinct()


def visibility_bases(user, record):
    """这个人凭什么能看到这条记录。

    返回两条依据里成立的那些：'managed_tenant' / 'own_record'。
    两条都成立是常态（owner 看自己在本公司做的事）。
    """
    bases = []
    if record.tenant_id is not None and record.tenant_id in managed_tenant_ids(user):
        bases.append('managed_tenant')
    if record.user_id is not None and record.user_id == user.pk:
        bases.append('own_record')
    return bases


def _record_visibility(branch, *, request, user, subject_type, subject_id,
                        tenant=None, candidates=None, tradeoffs=None,
                        constraints=None, rejected_reason=None):
    """审计可见性判定的留痕。

    操作者是这个登录用户 —— 可见性判定问的正是「他能看到什么」。
    """
    from audit.judgement import record_decision

    record_decision(
        point='audit_log_visibility',
        branch=branch,
        subject_type=subject_type,
        subject_id=subject_id,
        tenant=tenant,
        action_ref=f'user:{getattr(user, "pk", "")}',
        action_type='audit.visibility',
        summary=f'审计可见性判定：{branch}',
        rejected_reason=rejected_reason,
        candidates=candidates or [],
        tradeoffs=tradeoffs or [],
        constraints=constraints or [],
        principal_user=user,
    )


class AuditLogListView(generics.ListAPIView):
    """
    查询审计日志列表: GET /api/audit/logs/
    支持分页和过滤
    """
    serializer_class = AuditLogSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = visible_audit_logs(self.request.user)

        # 过滤条件
        action = self.request.query_params.get('action')
        if action:
            queryset = queryset.filter(action=action)

        resource_type = self.request.query_params.get('resource_type')
        if resource_type:
            queryset = queryset.filter(resource_type=resource_type)

        user_id = self.request.query_params.get('user_id')
        if user_id:
            queryset = queryset.filter(user_id=user_id)

        tenant_id = self.request.query_params.get('tenant_id')
        if tenant_id:
            queryset = queryset.filter(tenant_id=tenant_id)

        return queryset

    def list(self, request, *args, **kwargs):
        from audit.judgement import candidate, tradeoff

        user = request.user
        managed_ids = managed_tenant_ids(user)

        # 可见范围是一个**并集**，不是一个二选一 ——
        # 所以两个依据都被选中，selected_candidate_id 为空（没有单一胜出）。
        _record_visibility(
            'ALLOW_SCOPE',
            request=request,
            user=user,
            subject_type='user',
            subject_id=user.pk,
            candidates=[
                candidate(
                    'managed_tenants', '以 owner/admin 身份管理的租户的记录',
                    selected=True,
                    attributes={'tenant_ids': managed_ids},
                ),
                candidate(
                    'own_records', '本人提交的记录',
                    selected=True,
                    attributes={'user_id': user.pk},
                ),
            ],
            tradeoffs=[tradeoff(
                dimension='visibility_scope',
                preferred='owner/admin 看全公司记录，其他人只看自己提交的',
                rejected=['所有登录用户都能看全部租户的审计记录'],
                rationale='审计日志里有别人的 IP、User-Agent 和操作细节',
            )],
            constraints=[
                f'可管理的租户 {managed_ids}',
                '平台运营（is_staff）能看全部启用租户的记录',
            ],
        )

        queryset = self.get_queryset()

        # 分页
        page_size = request.query_params.get('page_size', 20)
        try:
            page_size = min(int(page_size), 100)
        except ValueError:
            page_size = 20

        page = request.query_params.get('page', 1)
        try:
            page = int(page)
        except ValueError:
            page = 1

        start = (page - 1) * page_size
        end = start + page_size

        logs = queryset[start:end]
        total = queryset.count()

        serializer = self.get_serializer(logs, many=True)
        return Response({
            'total': total,
            'page': page,
            'page_size': page_size,
            'results': serializer.data,
        })


class AuditLogDetailView(generics.RetrieveAPIView):
    """
    查询审计日志详情: GET /api/audit/logs/{id}/
    """
    serializer_class = AuditLogSerializer
    permission_classes = [IsAuthenticated]
    queryset = AuditLog.objects.all()

    def get_queryset(self):
        # 口径必须和列表端一致 —— 否则列表里看不到，点详情却能打开。
        return visible_audit_logs(self.request.user)

    def get_object(self):
        """详情可见性判定 —— 与列表同一份口径，但逐条留痕。

        不可见与不存在都按 404 回 —— 不能用状态码告诉探测者「这条记录存在」。
        """
        from audit.judgement import candidate, tradeoff

        user = self.request.user
        record = AuditLog.objects.filter(pk=self.kwargs['pk']).first()

        if record is None:
            _record_visibility(
                'REJECT_NOT_FOUND',
                request=self.request,
                user=user,
                subject_type='audit_log',
                subject_id=self.kwargs['pk'],
                rejected_reason='审计记录不存在',
                constraints=['按 404 处理，不透露记录是否存在'],
            )
            raise Http404

        bases = visibility_bases(user, record)
        candidates = [
            candidate(
                'managed_tenant', '以 owner/admin 身份管理的租户的记录',
                selected=('managed_tenant' in bases),
                attributes={'tenant_id': record.tenant_id},
            ),
            candidate(
                'own_record', '本人提交的记录',
                selected=('own_record' in bases),
                attributes={'user_id': record.user_id},
            ),
        ]

        if not bases:
            _record_visibility(
                'REJECT_NOT_VISIBLE',
                request=self.request,
                user=user,
                subject_type='audit_log',
                subject_id=record.pk,
                tenant=record.tenant,
                candidates=candidates,
                tradeoffs=[tradeoff(
                    dimension='record_visibility',
                    preferred='拒绝：这条记录不在可见范围里',
                    rejected=['放行这条记录'],
                    rationale='审计日志里有别人的 IP、User-Agent 和操作细节',
                )],
                constraints=[
                    f'记录所属租户 {record.tenant_id}',
                    f'记录提交人 {record.user_id}',
                    '按 404 处理，不透露记录是否存在',
                ],
                rejected_reason='既不是本人提交，也不属于他能管理的租户',
            )
            raise Http404

        if len(bases) == 2:
            branch = 'ALLOW_MANAGED_TENANT_AND_OWN_RECORD'
        elif bases[0] == 'managed_tenant':
            branch = 'ALLOW_MANAGED_TENANT'
        else:
            branch = 'ALLOW_OWN_RECORD'

        _record_visibility(
            branch,
            request=self.request,
            user=user,
            subject_type='audit_log',
            subject_id=record.pk,
            tenant=record.tenant,
            candidates=candidates,
            constraints=[
                f'成立依据 {"、".join(bases)}',
                f'记录所属租户 {record.tenant_id}',
                f'记录提交人 {record.user_id}',
            ],
        )
        return record
