"""
Invoices API Views
"""
import logging
from django.db import models
from django.http import HttpResponse
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from .models import InvoiceRequest
from .serializers import InvoiceRequestSerializer, InvoiceRequestCreateSerializer
from .pdf import generate_invoice_pdf
from audit.utils import record as record_audit
from fipai.mixins import WriteProtectedViewSet
from fipai.tenancy import current_workspace_membership, managed_tenant_ids
from subscriptions.models import Subscription
from teams.models import TeamMember
from tenants.eligibility import eligible_tenant_filters

logger = logging.getLogger(__name__)


class InvoiceRequestViewSet(WriteProtectedViewSet, viewsets.ModelViewSet):
    """发票申请管理。申请提交后由运营处理，用户不能自己改金额或抬头。"""
    queryset = InvoiceRequest.objects.all()
    permission_classes = [IsAuthenticated]
    serializer_class = InvoiceRequestSerializer

    def get_queryset(self):
        """谁能看发票。

        发票里有公司抬头、税号、金额 —— 这是公司的钱，只有 owner/admin
        和平台运营能看整个租户的发票。普通成员只能看**自己提交**的那一张。

        以前是「在职成员即可读整个租户的发票」，读写口径不一致：
        写要 owner/admin，读却人人都行。
        """
        user = self.request.user

        # 自己提交的发票谁都能看
        own = models.Q(user=user)
        # 整个租户的发票只给能管理这个租户的人
        managed = models.Q(tenant_id__in=managed_tenant_ids(user))

        return InvoiceRequest.objects.filter(own | managed).distinct()

    def _resolve_billing_tenant(self, request):
        """返回用于开票的企业租户，没有则返回 None。

        优先用**当前工作空间**（令牌里的租户上下文）——
        人在 B 公司提交的发票申请，不该开到 A 公司名下。
        以前固定取「最早的 owner 租户」，多工作空间的人会把账开到别的公司名下，
        而发票抬头、税号、金额都是按「这张票开给谁」填的。

        仍然要求 owner 角色：开票是公司财务动作，admin 不自动具备这个权限
        （与「租户信息只让 owner 改」的口径一致）。

        当前工作空间定不下来时（令牌里没有租户、或租户已失效），
        退回最早的一个 owner 租户 —— 与原有行为一致。
        """
        user = request.user

        membership = current_workspace_membership(request, user)
        if membership is not None and membership.role == 'owner':
            return membership.tenant

        fallback = (
            TeamMember.objects
            .filter(
                user=user,
                status='active',
                role='owner',
                **eligible_tenant_filters(),
            )
            .select_related('tenant')
            .order_by('tenant_id')
            .first()
        )
        return fallback.tenant if fallback else None

    def create(self, request, *args, **kwargs):
        """用户提交发票申请"""
        tenant = self._resolve_billing_tenant(request)
        if tenant is None:
            return Response(
                {'error': '当前账号没有可开票的企业租户，请先创建或加入企业后再申请发票'},
                status=status.HTTP_400_BAD_REQUEST
            )

        serializer = InvoiceRequestCreateSerializer(
            data=request.data,
            context={**self.get_serializer_context(), 'tenant': tenant},
        )
        if not serializer.is_valid():
            return Response({'error': serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data

        # 关联订阅 —— 归属已在序列化器里校验过，这里只负责取对象
        subscription = None
        if data.get('subscription_id'):
            try:
                subscription = Subscription.objects.select_related('plan').get(
                    id=data['subscription_id']
                )
            except Subscription.DoesNotExist:
                return Response({'error': '订阅不存在'}, status=status.HTTP_404_NOT_FOUND)

        # 创建发票申请
        invoice = InvoiceRequest.objects.create(
            user=request.user,
            tenant=tenant,
            subscription=subscription,
            invoice_type=data['invoice_type'],
            title=data['title'],
            tax_id=data.get('tax_id', ''),
            amount=data['amount'],
            status='pending'
        )

        record_audit(
            'invoice_request',
            request,
            tenant=tenant,
            resource_type='InvoiceRequest',
            resource_id=invoice.pk,
            details={
                'invoice_type': invoice.invoice_type,
                'amount': str(invoice.amount),
                'title': invoice.title,
            },
        )

        return Response(
            InvoiceRequestSerializer(invoice).data,
            status=status.HTTP_201_CREATED
        )

    @action(detail=True, methods=['get'])
    def status(self, request, pk=None):
        """查询发票状态"""
        invoice = self.get_object()
        return Response({
            'id': invoice.id,
            'status': invoice.status,
            'status_display': invoice.get_status_display(),
            'title': invoice.title,
            'amount': str(invoice.amount),
            'invoice_type': invoice.invoice_type,
            'invoice_type_display': invoice.get_invoice_type_display(),
            'invoice_no': invoice.invoice_no,
            'processed_at': invoice.processed_at,
            'process_note': invoice.process_note,
            'created_at': invoice.created_at,
        })

    @action(detail=True, methods=['get'])
    def pdf(self, request, pk=None):
        """下载发票 PDF"""
        invoice = self.get_object()

        if invoice.status not in ('approved', 'issued'):
            return Response(
                {'error': '发票未批准，无法下载 PDF'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            pdf_data = generate_invoice_pdf(invoice)
            response = HttpResponse(pdf_data, content_type='application/pdf')
            filename = f'invoice_{invoice.invoice_no or invoice.id}.pdf'
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            return response
        except Exception as e:
            logger.error(f'生成发票 PDF 失败: {e}')
            return Response(
                {'error': '生成 PDF 失败'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )