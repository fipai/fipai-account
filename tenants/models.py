from django.db import models
from django.conf import settings
import uuid


class Tenant(models.Model):
    """租户"""

    STATUS_CHOICES = [
        ('trial', '试用中'),
        ('active', '正式使用'),
        ('suspended', '已暂停'),
        ('cancelled', '已注销'),
    ]

    TENANT_TYPE_CHOICES = [
        ('personal', '个人租户'),
        ('enterprise', '企业租户'),
    ]

    SCALE_CHOICES = [
        ('1-50', '1-50 人'),
        ('51-200', '51-200 人'),
        ('201-500', '201-500 人'),
        ('501-1000', '501-1000 人'),
        ('1000+', '1000+ 人'),
    ]

    name = models.CharField(max_length=100, verbose_name="租户名称")
    slug = models.SlugField(unique=True)
    # Stable cross-product identity. The legacy numeric id remains the
    # DataCognis enterprise_id; this UUID is used by DecisionOps.
    tenant_uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    domain = models.CharField(max_length=100, blank=True)

    # 所有者
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='owned_tenants',
        verbose_name='所有者',
        null=True,
        blank=True
    )

    # 状态
    status = models.CharField('状态', max_length=20, choices=STATUS_CHOICES, default='trial')
    is_active = models.BooleanField(default=True)

    # 订阅信息
    current_plan = models.CharField('当前套餐', max_length=50, blank=True, default='')

    # Logo 和描述
    logo = models.URLField(blank=True, verbose_name="Logo URL")
    description = models.TextField(blank=True, verbose_name="描述")

    # 配额
    max_users = models.IntegerField('最大用户数', default=5)
    max_api_calls = models.IntegerField('月 API 调用次数', default=10000)

    # Phase 9 — 租户类型与企业字段
    type = models.CharField(
        '租户类型', max_length=16, choices=TENANT_TYPE_CHOICES, default='enterprise',
    )
    uscc = models.CharField(
        '统一社会信用代码', max_length=32, blank=True, db_index=True,
    )
    scale = models.CharField(
        '企业规模', max_length=16, choices=SCALE_CHOICES, blank=True,
    )
    industry = models.CharField('所属行业', max_length=64, blank=True)
    legal_representative = models.CharField('法定代表人', max_length=64, blank=True)
    verified_at = models.DateTimeField('认证时间', null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tenants_tenant"

    def __str__(self):
        return self.name

    @property
    def is_trial(self):
        return self.status == 'trial'

    @property
    def is_active_subscription(self):
        return self.status == 'active'

    @property
    def is_personal(self):
        return self.type == 'personal'

    @property
    def is_enterprise(self):
        return self.type == 'enterprise'


class TenantOnboarding(models.Model):
    """公司接入 AI 自运行的接入记录。

    一家公司一条：注册后选了哪条路径（从零开始 / 已有公司）、想让 AI 承担什么业务、
    AI 可以自主到哪一档。这些是「人机分工」的起点 —— 真正跑起来的自治场景由
    DecisionOps 的策略与 mandate 承载，不是在这里生成的。
    """

    PATH_CHOICES = [
        ('from_zero', '从零开始创建新公司'),
        ('existing_company', '已有公司，引入 AI 自运行'),
    ]

    AUTONOMY_CHOICES = [
        ('assist', 'AI 给建议，人来决策'),
        ('approve', 'AI 执行，关键动作人审'),
        ('auto', '授权范围内 AI 自主执行'),
    ]

    tenant = models.OneToOneField(
        Tenant, on_delete=models.CASCADE, related_name='onboarding', verbose_name='租户',
    )
    path = models.CharField(
        '接入路径', max_length=32, choices=PATH_CHOICES, blank=True, default='',
    )
    goal = models.TextField('想让 AI 承担的公司业务', blank=True, default='')
    autonomy = models.CharField(
        '授权档位', max_length=32, choices=AUTONOMY_CHOICES, blank=True, default='',
    )
    capabilities = models.JSONField('选中的业务能力', default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tenants_tenantonboarding"
        verbose_name = "公司接入记录"

    def __str__(self):
        return f"{self.tenant.name} · {self.get_path_display() or '未接入'}"


class TenantWorkspace(models.Model):
    """租户工作台的装配配置（FDE 的人工决定）。

    只存**人工决定**：哪个模块被显式打开/关掉、顺序、分组、备注。
    自动装配（按订阅算出来的建议）不落库 —— 落库就会和模块目录漂移，
    目录改一次，库里那份「建议」就成了过期真相。

    语义见 ``tenants.workspace_modules``：available 与 enabled 由后端实时算，
    这里存的东西只是「人在自动建议之上做了什么」。
    """

    tenant = models.OneToOneField(
        Tenant, on_delete=models.CASCADE, related_name='workspace', verbose_name='租户',
    )
    modules = models.JSONField('人工装配决定', default=dict, blank=True)
    # 每次写 +1：前端带版本号提交，版本对不上说明别人刚改过（乐观锁），
    # 同时当 cache bust 用 —— 菜单变了，iframe 不该还拿旧配置。
    layout_version = models.IntegerField('装配版本', default=0)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='workspace_updates',
        null=True,
        blank=True,
        verbose_name='最后修改人',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tenants_tenantworkspace"
        verbose_name = "租户工作台装配"

    def __str__(self):
        return f"{self.tenant.name} · v{self.layout_version}"


class Domain(models.Model):
    """域名绑定"""
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='domains')
    domain = models.CharField(max_length=100, unique=True)
    is_primary = models.BooleanField(default=False)
    
    class Meta:
        db_table = "tenants_domain"
    
    def __str__(self):
        return self.domain


class UsageRecord(models.Model):
    """用量记录"""
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='usage_records')
    date = models.DateField()
    api_calls = models.IntegerField(default=0)
    tokens_used = models.IntegerField(default=0)
    cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    
    class Meta:
        db_table = "tenants_usagerecord"
        unique_together = ['tenant', 'date']


class Bill(models.Model):
    """账单"""
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='bills')
    period_start = models.DateField()
    period_end = models.DateField()
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    is_paid = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = "tenants_bill"


class IndustryPackage(models.Model):
    """行业包 - 预定义的智能体集合"""
    name = models.CharField(max_length=100, verbose_name="包名称")
    version = models.CharField(max_length=20, default="1.0.0")
    description = models.TextField(blank=True)
    category = models.CharField(max_length=50, verbose_name="行业分类", default="通用")
    agents = models.JSONField(default=list, verbose_name="智能体配置")
    thumbnail = models.URLField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = "tenants_industrypackage"
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.name} ({self.version})"
    
    def get_agent_count(self):
        return len(self.agents)
