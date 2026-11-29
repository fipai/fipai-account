"""
Invoices Serializers
"""
from django.db.models import Q
from rest_framework import serializers

from subscriptions.models import Subscription

from .models import InvoiceRequest


class InvoiceRequestSerializer(serializers.ModelSerializer):
    """发票申请序列化器"""
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    invoice_type_display = serializers.CharField(source='get_invoice_type_display', read_only=True)
    user_email = serializers.CharField(source='user.email', read_only=True)
    tenant_name = serializers.CharField(source='tenant.name', read_only=True, allow_null=True)

    class Meta:
        model = InvoiceRequest
        fields = [
            'id', 'user', 'user_email', 'tenant', 'tenant_name',
            'subscription', 'invoice_type', 'invoice_type_display',
            'title', 'tax_id', 'amount', 'status', 'status_display',
            'processed_by', 'processed_at', 'process_note', 'invoice_no',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['user', 'tenant', 'subscription', 'status', 'processed_by', 'processed_at', 'invoice_no']


class InvoiceRequestCreateSerializer(serializers.Serializer):
    """创建发票申请序列化器"""
    invoice_type = serializers.ChoiceField(
        choices=[('normal', '普通发票'), ('vat', '增值税专用发票')],
        default='normal'
    )
    title = serializers.CharField(min_length=2, max_length=200)
    tax_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0.01, required=False)
    subscription_id = serializers.IntegerField(required=False)

    def validate_title(self, value):
        if len(value.strip()) < 2:
            raise serializers.ValidationError('发票抬头至少2个字符')
        return value.strip()

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError('金额必须大于0')
        return value

    def validate_subscription_id(self, value):
        """订阅必须是当前用户自己的（或他作为 owner 开的那个租户的）。

        不校验归属的话，任何登录用户都能拿别人的订阅 id 开一张发票申请。
        """
        request = self.context.get('request')
        if request is None:
            return value
        if not self._subscription_scope().filter(id=value).exists():
            raise serializers.ValidationError('订阅不存在或无权访问')
        return value

    def _subscription_scope(self):
        """这张发票能关联哪些订阅。

        口径：开票租户名下的订阅（谁来提交都能开这张票 —— 公司付的钱），
        加上「当前用户自己还没绑工作空间的那笔」（付了钱还没确认开通）。

        以前是「用户自己的任意订阅 ∪ 开票租户的订阅」——
        用户自己在**别的**工作空间买的订阅也能挂上来，
        于是金额按别家公司的套餐算、票却开到这家公司名下，两家的账混在一张发票里。
        """
        request = self.context.get('request')
        tenant = self.context.get('tenant')
        scope = Q()
        if tenant is not None:
            scope |= Q(tenant=tenant)
        scope |= Q(user=request.user, tenant__isnull=True)
        return Subscription.objects.filter(scope)

    def validate(self, attrs):
        """关联订阅时开票金额必须等于订阅金额，不允许前端自填。"""
        subscription_id = attrs.get('subscription_id')
        amount = attrs.get('amount')

        if not subscription_id:
            if amount is None:
                raise serializers.ValidationError('缺少开票金额')
            return attrs

        subscription = Subscription.objects.select_related('plan').filter(id=subscription_id).first()
        if subscription is None:
            raise serializers.ValidationError('订阅不存在或无权访问')

        server_amount = subscription.plan.price
        if subscription.plan.period == 'yearly':
            server_amount = subscription.plan.yearly_price

        if amount is None:
            attrs['amount'] = server_amount
        elif amount != server_amount:
            raise serializers.ValidationError(
                f'开票金额与订阅金额不一致，该订阅金额为 {server_amount} 元'
            )
        return attrs