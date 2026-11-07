"""
Subscriptions Serializers
"""
from django.core.exceptions import ObjectDoesNotExist
from rest_framework import serializers
from .models import SubscriptionPlan, Subscription


class SubscriptionPlanSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='get_product_display', read_only=True)
    tier_display = serializers.CharField(source='get_tier_display', read_only=True)
    period_display = serializers.CharField(source='get_period_display', read_only=True)

    class Meta:
        model = SubscriptionPlan
        fields = [
            'id', 'product', 'product_name', 'tier', 'tier_display',
            'period', 'period_display', 'name', 'description',
            'price', 'max_users', 'max_api_calls',
            'max_storage_gb', 'features'
        ]


class SubscriptionSerializer(serializers.ModelSerializer):
    plan = SubscriptionPlanSerializer(read_only=True)
    plan_detail = SubscriptionPlanSerializer(source='plan', read_only=True)
    is_active = serializers.BooleanField(read_only=True)
    # 订阅挂在哪个工作空间上。SerializerMethodField 而不是 CharField(source='tenant.name') ——
    # 租户可能已经被删掉，取不到属性时 DRF 会静默把整个字段从响应里删掉。
    tenant_name = serializers.SerializerMethodField()

    class Meta:
        model = Subscription
        fields = [
            'id', 'user', 'plan', 'plan_detail', 'status',
            'start_date', 'end_date', 'auto_renew', 'tenant', 'tenant_name',
            'is_active', 'created_at', 'updated_at'
        ]
        # tenant 只读：订阅挂在哪个租户上，是开通时按用户已有的成员关系定的，
        # 可写的话改一下就能把订阅挂到别人的租户去。
        read_only_fields = ['user', 'status', 'start_date', 'end_date', 'tenant']

    def get_tenant_name(self, obj):
        """订阅所在工作空间的名称；没绑租户（付了钱还没开通）时是空的。"""
        if obj.tenant_id is None:
            return None
        try:
            return obj.tenant.name
        except ObjectDoesNotExist:
            # 外键指向的行已经不在了 —— 不该让整个列表接口 500。
            return None


class SubscriptionCreateSerializer(serializers.Serializer):
    plan_id = serializers.IntegerField()
    auto_renew = serializers.BooleanField(default=True)
