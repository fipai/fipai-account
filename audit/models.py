"""
Audit Log Models
"""
import uuid

from django.db import models
from django.conf import settings

from fipai.net import client_ip


class AuditLog(models.Model):
    """审计日志"""

    ACTION_CHOICES = [
        ('login', '登录'),
        ('logout', '登出'),
        ('register', '注册'),
        ('password_change', '修改密码'),
        ('profile_update', '更新资料'),
        ('subscription_create', '创建订阅'),
        ('subscription_cancel', '取消订阅'),
        ('subscription_renew', '续费订阅'),
        ('refund_request', '申请退款'),
        ('invoice_request', '申请发票'),
        ('team_invite', '邀请成员'),
        ('team_accept', '接受邀请'),
        ('team_remove', '移除成员'),
        ('team_update_permissions', '修改成员产品权限'),
        ('tenant_create', '创建租户'),
        ('tenant_update', '更新租户'),
        ('2fa_enable', '启用2FA'),
        ('2fa_disable', '禁用2FA'),
        ('account_deletion', '账户注销'),
        ('payment_callback', '支付回调'),
    ]

    # 租户
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_logs',
        verbose_name='租户'
    )

    # 跨产品租户键。tenant 是整数外键，只在本库内有效；
    # 跨产品汇总要靠这个 UUID 对齐（契约层 schemas/jwt-claims.schema.json
    # 已把 tenant_uuid 列为必填 claim，各产品统一用它）。
    tenant_uuid = models.UUIDField(
        '租户UUID',
        null=True,
        blank=True,
        editable=False,
        db_index=True
    )

    # 用户
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_logs',
        verbose_name='用户'
    )

    # 操作
    action = models.CharField('操作类型', max_length=50, choices=ACTION_CHOICES, db_index=True)
    resource_type = models.CharField('资源类型', max_length=50, blank=True)
    resource_id = models.CharField('资源ID', max_length=50, blank=True)

    # 详情（JSON 格式存储）
    details = models.JSONField('详情', default=dict)

    # 请求信息
    ip_address = models.GenericIPAddressField('IP地址', null=True, blank=True)
    user_agent = models.TextField('User Agent', blank=True)

    # 时间
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'audit_log'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'created_at']),
            models.Index(fields=['tenant_uuid', 'created_at']),
            models.Index(fields=['user', 'created_at']),
            models.Index(fields=['action', 'created_at']),
        ]

    def __str__(self):
        return f"{self.action} - {self.user} @ {self.created_at}"

    @classmethod
    def log(cls, action, user=None, tenant=None, tenant_uuid=None,
            resource_type='', resource_id='', details=None, request=None):
        """创建审计日志的便捷方法"""
        kwargs = {
            'action': action,
            'user': user,
            'tenant': tenant,
            'tenant_uuid': tenant_uuid,
            'resource_type': resource_type,
            'resource_id': resource_id,
            'details': details or {},
        }

        if request:
            kwargs['ip_address'] = cls._get_client_ip(request)
            kwargs['user_agent'] = request.META.get('HTTP_USER_AGENT', '')[:500]

        return cls.objects.create(**kwargs)

    @staticmethod
    def _get_client_ip(request):
        """从请求中获取客户端 IP。

        统一走 ``fipai.net.client_ip`` —— 原来这里读的是 X-Forwarded-For 的
        **第一段**，而 nginx 的 ``$proxy_add_x_forwarded_for`` 是追加式的，
        第一段是客户端自己塞的，可以伪造。审计日志里的 IP 如果能被伪造，
        这条日志就失去证据价值。
        """
        ip = client_ip(request)
        # ``ip_address`` 是 GenericIPAddressField —— 塞 'unknown' 进去是脏数据，
        # 拿不到就留空。
        return None if ip == 'unknown' else ip


class Judgement(models.Model):
    """判断留痕 —— 一次判定落库之后的那一行。

    **形状不是本产品自己定的**：契约层 `08Contract/schemas/judgement-record.schema.json`
    是五个产品共用的列规格（一份 judgement 文档 + 几个用于查询的索引列）。
    表名固定叫 `judgements` —— 跨产品汇总按表名找源。

    **索引列全是文档里对应值的投影，不是另存一份** —— 同一件事记两遍必然分叉，
    分叉之后没人知道该信哪一份。校验规则写在那份 schema 的 `x-fip-consistency` 里。

    租户两列都直接有值：Account 是 `tenant_uuid` 的**源头**，
    本地键是 `tenants_tenant.id`、跨产品键是 `Tenant.tenant_uuid`，不需要换算。
    """

    id = models.UUIDField('判断唯一标识', primary_key=True, editable=False, default=uuid.uuid4)
    # 本地租户键（tenants_tenant.id）
    tenant_id = models.BigIntegerField('本地租户ID', null=True, blank=True)
    # 跨产品统一租户键 —— Account 的 tenant_uuid，它就是源头，不需要换算
    tenant_uuid = models.UUIDField('跨产品租户UUID', null=True, blank=True)
    produced_at = models.DateTimeField('判断产生时刻', db_index=True)
    subject_type = models.CharField('被判断对象类型', max_length=100)
    subject_id = models.CharField('被判断对象标识', max_length=128)
    # 这次判断产生的动作/效果的引用。被拒绝的判定没有动作。
    action_ref = models.CharField('动作引用', max_length=128, null=True, blank=True)
    basis_method = models.CharField('判断方法', max_length=16)
    basis_rule_ref = models.CharField('规则集指纹', max_length=200, null=True, blank=True)
    # 置信度恒为 1 —— 说的是「判定是确定的 / 已被拍定」，不是「判定是对的」
    confidence_score = models.DecimalField('置信度', max_digits=4, decimal_places=3)
    simulation_is_mock = models.BooleanField('是否模拟')
    # 完整的 judgement 文档 —— 它才是权威来源，上面的索引列都是它的投影
    judgement = models.JSONField('判断文档')

    class Meta:
        db_table = 'judgements'
        ordering = ['-produced_at']
        indexes = [
            models.Index(fields=['tenant_uuid', 'produced_at']),
            models.Index(fields=['tenant_id', 'produced_at']),
            models.Index(fields=['subject_type', 'subject_id']),
            models.Index(fields=['basis_method']),
        ]

    def __str__(self):
        return f"{self.subject_type}:{self.subject_id} ({self.basis_method})"
