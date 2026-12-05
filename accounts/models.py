"""
Accounts App Models
"""
from django.db import models
from django.conf import settings
from django.utils import timezone
import hashlib
import json
import uuid


def user_display_name(user):
    """用户的展示名，取值优先级：档案显示名 → 姓名 → 用户名。

    Django 默认的 auth.User **没有** name 属性，所以序列化字段写
    source='user.name' 时 DRF 会抛 SkipField —— 那个字段直接从响应里消失，
    不报错、不留痕，接口看着正常但前端永远拿不到值。
    展示名一律走这个函数，别再散着写 source='....name'。
    """
    if user is None:
        return ''
    profile = getattr(user, 'profile', None)
    return (
        getattr(profile, 'display_name', '')
        or user.first_name
        or user.username
        or ''
    )


def user_phone(user):
    """用户的手机号，取不到返回空串。

    手机号不在 auth.User 上，两种绑定方式都认：
    1. 早期「手机号注册」把手机号直接写成 username（纯数字）；
    2. 后来的账号档案 AccountProfile.phone。

    只看 username 会把后台建的账号（username 是 admin / tester 这类标识）
    的手机号报成用户名；只看档案会漏掉那批老账号。取不到就返回空串 ——
    前端显示 '-'，不能因为缺档案就 500。
    """
    if user is None:
        return ''
    username = (user.username or '').strip()
    if username.isdigit():
        return username
    profile = getattr(user, 'profile', None)
    return (getattr(profile, 'phone', None) or '')


class AuthThrottle(models.Model):
    """认证限流计数 —— 失败尝试的事实来源。

    **为什么落库而不是放 cache**：gunicorn 多 worker 下 Django 默认的
    LocMemCache 每个进程一份，攻击者轮着打就能把每个进程的额度各用一遍，
    等于把限流上限乘以了 worker 数。DB 是唯一跨 worker 共享的地方。

    **计数口径**：`failures` 是当前窗口内的失败次数，`window_started_at`
    是窗口起点；窗口过了自动从 0 重新数。`blocked_until` 是封禁到期时刻 ——
    封禁在"第 N 次失败"那一刻就写好了，不是在检查时临时算出来的，
    所以封禁期间每次检查都只是一次读。
    """

    scope = models.CharField('限流维度', max_length=48)
    key = models.CharField('限流键', max_length=64)
    failures = models.PositiveIntegerField('失败次数', default=0)
    window_started_at = models.DateTimeField('窗口起点')
    blocked_until = models.DateTimeField('封禁到期', null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'accounts_auth_throttle'
        constraints = [
            models.UniqueConstraint(
                fields=['scope', 'key'], name='uniq_accounts_auth_throttle_scope_key',
            ),
        ]

    def __str__(self):
        return f'{self.scope}:{self.key} ({self.failures})'


class TwoFactorAuth(models.Model):
    """二次认证配置"""

    METHOD_CHOICES = [
        ('totp', 'TOTP authenticator'),
        ('sms', 'SMS code'),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='two_factor_auth',
        verbose_name='用户'
    )
    enabled = models.BooleanField('是否启用', default=False)
    method = models.CharField('认证方式', max_length=10, choices=METHOD_CHOICES, default='totp')
    secret = models.CharField('TOTP密钥（加密）', max_length=512, blank=True)
    backup_codes = models.JSONField('备用码哈希列表', default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'accounts_two_factor_auth'

    def __str__(self):
        return f"2FA for {self.user.username} - {'enabled' if self.enabled else 'disabled'}"

    def set_totp_secret(self, plaintext: str) -> None:
        """Encrypt a TOTP seed before assigning it to the persisted field."""
        from .totp_crypto import encrypt_totp_secret

        self.secret = encrypt_totp_secret(plaintext)

    def get_totp_secret(self) -> str:
        """Return the decrypted TOTP seed or fail closed."""
        from .totp_crypto import decrypt_totp_secret

        return decrypt_totp_secret(self.secret)

    def get_backup_codes_plain(self) -> list:
        """获取明文备份码（仅在新设置时调用）"""
        # backup_codes 存储的是哈希后的值，这里用于初始设置时返回明文
        return []

    @staticmethod
    def hash_code(code: str) -> str:
        """哈希备份码"""
        return hashlib.sha256(code.encode()).hexdigest()


class AccountDeletionRequest(models.Model):
    """账户注销申请"""

    STATUS_CHOICES = [
        ('pending', '待处理'),
        ('approved', '已批准'),
        ('rejected', '已拒绝'),
        ('completed', '已完成'),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='deletion_requests',
        verbose_name='用户'
    )
    reason = models.TextField('注销原因', blank=True)
    status = models.CharField('状态', max_length=20, choices=STATUS_CHOICES, default='pending')
    requested_at = models.DateTimeField('申请时间', auto_now_add=True)
    processed_at = models.DateTimeField('处理时间', null=True, blank=True)
    processed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='processed_deletions',
        verbose_name='处理人'
    )
    # 数据匿名化标记
    data_anonymized = models.BooleanField('数据已匿名化', default=False)
    anonymized_at = models.DateTimeField('匿名化时间', null=True, blank=True)

    class Meta:
        db_table = 'accounts_deletion_request'
        ordering = ['-requested_at']

    def __str__(self):
        return f"Deletion request for {self.user.username} - {self.status}"


class SMSCode(models.Model):
    """验证码记录（手机短信 / 邮件 6 位码共用）"""

    PURPOSE_CHOICES = [
        ('register', '注册'),
        ('login', '登录'),
    ]

    phone = models.CharField('手机号', max_length=20, blank=True)
    email = models.EmailField('邮箱', blank=True, db_index=True)
    code = models.CharField('验证码', max_length=6)
    purpose = models.CharField('用途', max_length=20, choices=PURPOSE_CHOICES)
    is_used = models.BooleanField('已使用', default=False)
    attempts = models.PositiveIntegerField('校验尝试次数', default=0)
    expires_at = models.DateTimeField('过期时间')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'accounts_sms_code'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['phone', 'purpose', 'is_used'], name='acct_sms_phone_purpose_idx'),
            models.Index(fields=['email', 'purpose', 'is_used'], name='acct_sms_email_purpose_idx'),
        ]

    def __str__(self):
        identifier = self.phone or self.email
        return f"{identifier} - {self.purpose}"

    def is_expired(self):
        return timezone.now() > self.expires_at


class EmailVerification(models.Model):
    """邮箱验证码记录（保留用于公司邮箱验证）"""

    email = models.EmailField('邮箱', db_index=True)
    hashed_token = models.CharField('Token哈希', max_length=64, unique=True, db_index=True)
    token_type = models.CharField('类型', max_length=20, default='register')
    is_used = models.BooleanField('已使用', default=False)
    expires_at = models.DateTimeField('过期时间')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'accounts_email_verification'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.email} - {self.token_type}"

    def is_expired(self):
        return timezone.now() > self.expires_at

    def mark_used(self):
        self.is_used = True
        self.save(update_fields=['is_used'])

    @classmethod
    def create_verification(cls, email: str, token: str, token_type: str = 'register') -> 'EmailVerification':
        """创建验证码记录"""
        from .verification import hash_token
        return cls.objects.create(
            email=email,
            hashed_token=hash_token(token),
            token_type=token_type,
            expires_at=timezone.now() + timezone.timedelta(hours=24),
        )


class AuthSession(models.Model):
    """Server-side refresh-token family state."""

    sid = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='auth_sessions',
    )
    current_refresh_jti = models.CharField(max_length=255)
    expires_at = models.DateTimeField(db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    revoked_reason = models.CharField(max_length=64, blank=True)
    reuse_detected_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'accounts_auth_session'
        indexes = [
            models.Index(fields=['user', 'revoked_at'], name='acct_session_user_rev_idx'),
        ]


class LoginChallenge(models.Model):
    """One-time second-factor challenge; the bearer is never persisted."""

    #: 二次因子最多试几次。超过就作废 —— 6 位验证码可以爆破，
    #: 没有上限时一个 challenge 就够试出全部组合。
    MAX_ATTEMPTS = 5

    challenge_hash = models.CharField(max_length=64, unique=True, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='login_challenges',
    )
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'accounts_login_challenge'
        indexes = [
            models.Index(fields=['user', 'used_at'], name='acct_challenge_user_idx'),
        ]

    @staticmethod
    def hash_bearer(bearer: str) -> str:
        return hashlib.sha256(bearer.encode('utf-8')).hexdigest()

    @classmethod
    def create_for_user(cls, user, lifetime=None):
        """Create a >=256-bit bearer and invalidate the user's older challenges."""
        import secrets
        from django.db import transaction

        lifetime = lifetime or timezone.timedelta(minutes=5)
        with transaction.atomic():
            type(user).objects.select_for_update().get(pk=user.pk)
            now = timezone.now()
            cls.objects.filter(user=user, used_at__isnull=True).update(used_at=now)
            bearer = secrets.token_urlsafe(32)
            challenge = cls.objects.create(
                user=user,
                challenge_hash=cls.hash_bearer(bearer),
                expires_at=now + lifetime,
            )
        return challenge, bearer


class AccountProfile(models.Model):
    """扩展用户档案：个人/企业区分、第三方登录标识、地域、头像。

    Phase 9 引入：与 Django 默认 auth_user 一对一关联，
    缺失不会破坏旧用户，调用方用 getattr(user, 'profile', None) 兜底。
    """

    ACCOUNT_TYPE_CHOICES = [
        ('personal', '个人'),
        ('enterprise', '企业'),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='profile',
        verbose_name='用户',
    )
    account_type = models.CharField(
        '账户类型', max_length=16, choices=ACCOUNT_TYPE_CHOICES, default='personal',
    )
    phone = models.CharField(
        '手机号', max_length=20, null=True, blank=True, unique=True,
        help_text='短信验证码登录用的手机号；null 表示未绑定',
    )
    display_name = models.CharField('显示名', max_length=64, blank=True)
    wechat_unionid = models.CharField(
        '微信 unionid', max_length=64, blank=True, db_index=True,
    )
    wechat_openid = models.CharField(
        '微信 openid', max_length=64, blank=True, db_index=True,
    )
    avatar_url = models.URLField(blank=True)
    region = models.CharField(max_length=32, blank=True)
    tos_accepted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'accounts_profile'
        indexes = [
            models.Index(fields=['wechat_unionid']),
            models.Index(fields=['wechat_openid']),
        ]

    def __str__(self):
        return f"{self.user.username} ({self.account_type})"
