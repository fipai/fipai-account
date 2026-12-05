from django.contrib.auth import get_user_model
from rest_framework import serializers

User = get_user_model()


class UserSerializer(serializers.ModelSerializer):
    """当前用户信息（/api/auth/me/）"""

    # 额外字段
    is_tenant_admin = serializers.SerializerMethodField()
    tenant_id = serializers.SerializerMethodField()
    tenant_name = serializers.SerializerMethodField()
    account_type = serializers.SerializerMethodField()
    tenant_type = serializers.SerializerMethodField()
    subscriptions = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    name = serializers.CharField(source='first_name', read_only=True)
    display_name = serializers.SerializerMethodField()
    avatar_url = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            'id', 'username', 'email', 'first_name', 'phone', 'name',
            'display_name', 'avatar_url',
            'date_joined', 'is_staff', 'is_active',
            'is_tenant_admin', 'tenant_id', 'tenant_name',
            'account_type', 'tenant_type',
            'subscriptions'
        )
        read_only_fields = fields

    def get_account_type(self, obj):
        """这个**账号**是什么类型（注册时选的：个人 / 企业）。"""
        profile = getattr(obj, 'profile', None)
        return getattr(profile, 'account_type', None)

    def get_tenant_type(self, obj):
        """当前**工作空间**是什么类型（租户属性）。

        和 account_type 是两回事：账号类型是注册时选的，工作空间类型是租户自己的。
        管理员后台建的个人账号在一个企业租户里很常见，两个值本来就可能不同。
        """
        membership = self._primary_membership(obj)
        return membership.tenant.type if membership else None

    def get_is_tenant_admin(self, obj):
        """是否是某个租户的管理员"""
        from teams.models import TeamMember
        return TeamMember.objects.filter(
            user=obj, role__in=['owner', 'admin'], status='active'
        ).exists()

    def _primary_membership(self, obj):
        """返回当前用户的主租户成员关系。

        以请求上下文里的 JWT tenant_id 为准 —— 那是鉴权真正使用的租户，
        前端拿到的 tenant_id 必须和它一致，否则显示的租户与实际权限错位。
        没有请求上下文时退回最早的可用成员关系（按成员关系 id 排序 = 加入顺序），
        不再让数据库返回顺序决定结果。

        判定本身在 ``fipai/tenancy.py::current_workspace_membership`` ——
        订阅收窄用的是同一个口径，两边不能各写各的。
        """
        from fipai.tenancy import current_workspace_membership

        cached = getattr(self, '_membership_cache', None)
        if cached is None:
            cached = self._membership_cache = {}

        key = obj.pk
        if key in cached:
            return cached[key]

        request = self.context.get('request')
        membership = current_workspace_membership(request, obj)
        cached[key] = membership
        return membership

    def get_tenant_id(self, obj):
        """获取主租户 ID"""
        membership = self._primary_membership(obj)
        return membership.tenant_id if membership else None

    def get_tenant_name(self, obj):
        """获取主租户名称"""
        membership = self._primary_membership(obj)
        return membership.tenant.name if membership else None

    def get_subscriptions(self, obj):
        """获取用户的订阅信息

        只列**还生效**的订阅。过期订阅的 status 永远不会变成 'expired'
        （全项目没有代码改它），只按 status 过滤会把过期的那条一起列出来，
        响应里 status='active' 而 is_active=False，自相矛盾。

        并且只列**当前工作空间**的订阅：同一个响应里 tenant_id 说「你在 B 公司」，
        订阅列表里却混着 A 公司的产品，界面会照着列表显示别家的公司买了什么。
        还没绑工作空间的那笔算当前工作空间的（开通时会按请求里的租户上下文绑上来）。
        """
        from django.db.models import Q
        from django.utils import timezone

        from subscriptions.models import Subscription
        from subscriptions.serializers import SubscriptionSerializer
        subs = Subscription.objects.filter(
            user=obj, status='active', end_date__gt=timezone.now(),
        )
        membership = self._primary_membership(obj)
        if membership is not None:
            subs = subs.filter(
                Q(tenant_id=membership.tenant_id) | Q(tenant__isnull=True)
            )
        return SubscriptionSerializer(subs, many=True).data

    def get_display_name(self, obj):
        """从 AccountProfile 拉显示名（Phase 9 字段）"""
        profile = getattr(obj, 'profile', None)
        if profile is None:
            return None
        return profile.display_name or None

    def get_phone(self, obj):
        """手机号走统一口径 accounts.models.user_phone。

        原来写的是 source='username' —— 后台建的账号 username 是 admin / tester
        这类标识，/me 就把用户名当手机号报出去了。口径与成员列表、邀请校验一致。
        """
        from accounts.models import user_phone
        return user_phone(obj)

    def get_avatar_url(self, obj):
        """从 AccountProfile 拉头像 URL（Phase 9 字段）"""
        profile = getattr(obj, 'profile', None)
        if profile is None:
            return None
        return profile.avatar_url or None


class ProfileUpdateSerializer(serializers.ModelSerializer):
    """更新个人资料：只有姓名和邮箱可写。

    UserSerializer 是纯读的（read_only_fields = fields），拿它做更新会把
    first_name 直接丢掉并且照样返回 200 —— 看起来保存成功，其实没落库。
    """

    class Meta:
        model = User
        fields = ('first_name', 'email')
        extra_kwargs = {
            'first_name': {'required': False, 'allow_blank': True, 'max_length': 150},
            'email': {'required': False, 'allow_blank': False},
        }

    def validate_email(self, value):
        value = value.strip().lower()
        if not value:
            raise serializers.ValidationError('邮箱不能为空。')
        qs = User.objects.filter(email__iexact=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('该邮箱已被注册。')
        return value

    def validate_first_name(self, value):
        return value.strip()


class RegisterSerializer(serializers.ModelSerializer):
    """注册：username, email, password, name"""
    password = serializers.CharField(write_only=True, min_length=8, style={'input_type': 'password'})
    name = serializers.CharField(required=False, allow_blank=True, default='')

    class Meta:
        model = User
        fields = ('username', 'email', 'password', 'name')

    def validate_username(self, value):
        if User.objects.filter(username=value).exists():
            raise serializers.ValidationError('该用户名已被使用。')
        return value

    def validate_email(self, value):
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError('该邮箱已被注册。')
        return value

    def create(self, validated_data):
        user = User.objects.create_user(
            username=validated_data['username'],
            email=validated_data['email'],
            password=validated_data['password'],
            first_name=validated_data.get('name', ''),
        )
        return user


class SendCodeSerializer(serializers.Serializer):
    """发送验证码请求"""
    phone = serializers.CharField(max_length=20)
    purpose = serializers.ChoiceField(choices=['register', 'login'])

    def validate_phone(self, value):
        import re
        if not re.match(r'^1[3-9]\d{9}$', value):
            raise serializers.ValidationError('手机号格式不正确')
        return value


class RegisterPhoneSerializer(serializers.Serializer):
    """手机号注册"""
    phone = serializers.CharField(max_length=20)
    code = serializers.CharField(max_length=6)
    password = serializers.CharField(min_length=8, write_only=True)

    def validate_phone(self, value):
        import re
        if not re.match(r'^1[3-9]\d{9}$', value):
            raise serializers.ValidationError('手机号格式不正确')
        return value


class LoginPhoneSerializer(serializers.Serializer):
    """手机号登录"""
    phone = serializers.CharField(max_length=20)
    code = serializers.CharField(max_length=6)

    def validate_phone(self, value):
        import re
        if not re.match(r'^1[3-9]\d{9}$', value):
            raise serializers.ValidationError('手机号格式不正确')
        return value


class TenantSwitchSerializer(serializers.Serializer):
    """Validate a requested tenant context without querying tenant existence."""

    tenant_id = serializers.IntegerField(min_value=1)


# =============================================================================
# Phase 9 — 个人/企业注册 + 邮箱密码登录
# =============================================================================

from django.core.validators import RegexValidator


class RegisterPersonalSerializer(serializers.Serializer):
    """POST /api/auth/register/personal/"""

    name = serializers.CharField(max_length=64)
    phone = serializers.CharField(
        required=False, allow_blank=True, max_length=20,
        validators=[RegexValidator(r'^1[3-9]\d{9}$', message='手机号格式不正确')],
    )
    email = serializers.EmailField(required=False, allow_blank=True)
    code = serializers.CharField(max_length=6, min_length=6)
    password = serializers.CharField(min_length=8, max_length=64, write_only=True)
    tos_accepted = serializers.BooleanField()

    def validate(self, attrs):
        if not attrs.get('tos_accepted'):
            raise serializers.ValidationError({'tos_accepted': '必须同意用户协议和隐私政策'})
        phone = attrs.get('phone', '')
        email = attrs.get('email', '')
        if not phone and not email:
            raise serializers.ValidationError('手机号和邮箱至少填一个')
        if phone and email:
            raise serializers.ValidationError('手机号和邮箱只能填一个')
        return attrs


class RegisterEnterpriseSerializer(RegisterPersonalSerializer):
    """POST /api/auth/register/enterprise/"""

    company_name = serializers.CharField(max_length=128)
    uscc = serializers.CharField(
        max_length=32,
        validators=[RegexValidator(r'^[0-9A-Z]{18}$', message='统一社会信用代码为18位字母数字')],
    )
    scale = serializers.CharField(max_length=16)
    industry = serializers.CharField(max_length=64)
    legal_representative = serializers.CharField(
        max_length=64, required=False, allow_blank=True, default='',
    )

    def validate_scale(self, value):
        from tenants.models import Tenant
        valid = {k for k, _ in Tenant.SCALE_CHOICES}
        if value not in valid:
            raise serializers.ValidationError(f'企业规模必须是 {sorted(valid)} 之一')
        return value


class RegisterJoinSerializer(RegisterPersonalSerializer):
    """POST /api/auth/register/join/ — 凭邀请码加入已有公司"""

    invite_code = serializers.CharField(max_length=128)


class LoginEmailSerializer(serializers.Serializer):
    """POST /api/auth/login/email/"""

    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)


class SendEmailCodeSerializer(serializers.Serializer):
    """POST /api/auth/send-email-code/"""

    email = serializers.EmailField()
    purpose = serializers.ChoiceField(choices=['register', 'login'], default='register')
