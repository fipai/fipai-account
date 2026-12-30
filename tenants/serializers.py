"""
Tenant Serializers
"""
from django.utils import timezone
from rest_framework import serializers
from .models import Tenant, TenantOnboarding
from .workspace_modules import validate_modules


class TenantWorkspaceSerializer(serializers.Serializer):
    """工作台装配配置的写入校验。

    只校验形状与「模块是否存在于目录」—— 装配语义（available/enabled 怎么算）
    在 ``tenants.workspace_modules``，不在这里重复实现一遍。
    """

    modules = serializers.JSONField(required=False)
    layout_version = serializers.IntegerField(required=False)

    def validate_modules(self, value):
        normalized, error = validate_modules(value)
        if error:
            raise serializers.ValidationError(error)
        return normalized


class TenantOnboardingSerializer(serializers.ModelSerializer):
    """公司接入 AI 自运行的接入记录。"""

    class Meta:
        model = TenantOnboarding
        fields = [
            'id', 'path', 'goal', 'autonomy', 'capabilities',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_path(self, value):
        valid = {choice[0] for choice in TenantOnboarding.PATH_CHOICES}
        if value and value not in valid:
            raise serializers.ValidationError('接入路径不合法')
        return value

    def validate_autonomy(self, value):
        valid = {choice[0] for choice in TenantOnboarding.AUTONOMY_CHOICES}
        if value and value not in valid:
            raise serializers.ValidationError('授权档位不合法')
        return value

    def validate_capabilities(self, value):
        if value in (None, ''):
            return []
        if not isinstance(value, list):
            raise serializers.ValidationError('业务能力必须是列表')
        if any(not isinstance(item, str) for item in value):
            raise serializers.ValidationError('业务能力必须是字符串列表')
        return value


class TenantSerializer(serializers.ModelSerializer):
    owner_name = serializers.SerializerMethodField()
    owner_email = serializers.SerializerMethodField()
    subscribed_products = serializers.SerializerMethodField()
    onboarding = serializers.SerializerMethodField()
    member_count = serializers.SerializerMethodField()
    seat_usage = serializers.SerializerMethodField()
    seat_limit = serializers.IntegerField(source='max_users', read_only=True)

    UPDATE_FIELDS = {'name', 'slug', 'domain', 'logo', 'description'}

    def get_owner_name(self, obj):
        """公司负责人的展示名。

        原来写的是 source='owner.name' —— Django 的 auth.User 没有 name 属性，
        DRF 对 read_only 字段取不到属性时抛 SkipField，owner_name 就从响应里
        整个消失了，门户「联系管理员」那行一直显示不出来。
        """
        from accounts.models import user_display_name
        return user_display_name(obj.owner)

    def get_owner_email(self, obj):
        """公司负责人的邮箱。

        原来写的是 source='owner.email' —— 同样的坑：owner 是可空字段，
        没有 owner 时 DRF 静默把这个字段从响应里删掉，前端拿到的
        owner_email 是 undefined 而不是空串。
        """
        return getattr(obj.owner, 'email', '') or ''

    def get_subscribed_products(self, obj):
        """租户当前有效订阅覆盖的产品 key。

        成员靠它判断「公司已经买了这个产品，只是还没给我权限」，
        否则页面上只会看到产品全锁着。
        """
        subscriptions = getattr(obj, 'active_subscriptions', None)
        if subscriptions is None:
            from subscriptions.models import Subscription

            subscriptions = Subscription.objects.filter(
                tenant_id=obj.id,
                status='active',
                end_date__gt=timezone.now(),
            ).select_related('plan')

        return sorted({subscription.plan.product for subscription in subscriptions})

    def get_onboarding(self, obj):
        """公司接入记录（还没接入过时是 null）。"""
        record = getattr(obj, 'onboarding', None)
        if record is None:
            return None
        return TenantOnboardingSerializer(record).data

    def get_member_count(self, obj):
        """在职成员数。

        席位要讲「已用 / 上限」—— 只给上限，用户不知道还剩几个位置，
        也不知道自己该不该再拉人进来。
        """
        members = getattr(obj, 'active_members', None)
        if members is not None:
            return len(members)

        from teams.models import TeamMember

        return TeamMember.objects.filter(tenant_id=obj.id, status='active').count()

    def get_seat_usage(self, obj):
        """已占用席位：在职成员 + 未过期的待接受邀请。

        与后端拦截加人时用的是同一个口径（tenants.quota.seat_usage）。
        页面显示「已用 / 上限」必须和实际能不能加进来一致 ——
        否则管理员看到还有位置，一发邀请就被 400 挡回来。
        """
        members = getattr(obj, 'active_members', None)
        invitations = getattr(obj, 'pending_invitations', None)
        if members is not None and invitations is not None:
            return len(members) + len(invitations)

        from tenants.quota import seat_usage

        return seat_usage(obj)

    class Meta:
        model = Tenant
        fields = [
            'id', 'tenant_uuid', 'name', 'slug', 'domain', 'owner', 'owner_name', 'owner_email',
            'status', 'is_active', 'current_plan', 'logo', 'description',
            'max_users', 'max_api_calls', 'created_at', 'updated_at',
            'subscribed_products', 'onboarding', 'member_count',
            'seat_usage', 'seat_limit',
        ]
        read_only_fields = [
            'id', 'tenant_uuid', 'owner', 'status', 'is_active', 'current_plan',
            'max_users', 'max_api_calls', 'created_at', 'updated_at'
        ]

    def validate(self, attrs):
        request = self.context.get('request')
        if request and request.method in ('PUT', 'PATCH'):
            disallowed_fields = set(self.initial_data) - self.UPDATE_FIELDS
            if disallowed_fields:
                raise serializers.ValidationError({
                    field: 'This field cannot be updated through the tenant endpoint.'
                    for field in sorted(disallowed_fields)
                })
        return attrs


class TenantCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tenant
        fields = ['name', 'slug', 'description', 'logo']

    def create(self, validated_data):
        # 创建租户并将当前用户设为所有者
        validated_data['owner'] = self.context['request'].user
        tenant = Tenant.objects.create(**validated_data)
        # 自动创建 owner 成员关系
        from teams.models import TeamMember
        TeamMember.objects.create(
            tenant=tenant,
            user=self.context['request'].user,
            role='owner',
            status='active',
        )
        return tenant
