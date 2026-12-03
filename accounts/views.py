from typing import Optional
from urllib.parse import urlencode

from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework_simplejwt.views import TokenRefreshView
from django.conf import settings
from django.contrib.auth import get_user_model, authenticate
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.utils import timezone

from .serializers import (
    RegisterSerializer, UserSerializer, ProfileUpdateSerializer,
    SendCodeSerializer, RegisterPhoneSerializer, LoginPhoneSerializer,
    TenantSwitchSerializer,
    RegisterPersonalSerializer, RegisterEnterpriseSerializer,
    RegisterJoinSerializer,
    LoginEmailSerializer, SendEmailCodeSerializer,
)
from .models import (
    SMSCode, TwoFactorAuth, AccountDeletionRequest, LoginChallenge,
    AccountProfile,
)
from .sms import generate_code, get_sms_client, SMS_CODE_EXPIRE_MINUTES, SMS_DAILY_LIMIT
from .authentication import CookieOrHeaderJWTAuthentication
from .mail import is_console_email_backend
from .code_guard import (
    CODE_EXHAUSTED,
    CODE_LOCKED,
    CodeVerification,
    verify_code,
)
from .rate_limit import (
    SCOPE_EMAIL_SEND_IP_HOUR,
    SCOPE_EMAIL_SEND_IP_MINUTE,
    SCOPE_PASSWORD_ACCOUNT,
    SCOPE_PASSWORD_IP,
    SCOPE_SMS_SEND_IP_HOUR,
    SCOPE_SMS_SEND_IP_MINUTE,
    SCOPE_SMS_SEND_PHONE_MINUTE,
    check,
    limit_of,
    record_failure,
    reset,
    reserve,
    throttle_key,
)
from audit.utils import record as record_audit
from fipai.net import client_ip
from fipai.tenancy import scope_to_workspace
from .oauth_wechat import WeChatOAuth, WeChatOAuthError
import accounts.totp_service as totp_service
from subscriptions.models import Subscription
from payments.models import PaymentTransaction
from teams.models import TeamMember, Invitation
from teams.invitations import (
    InvitationJoinError,
    assert_invitation_joinable,
    bind_invitation_member,
)
from tenants.models import Tenant
from django.contrib.auth.hashers import check_password

User = get_user_model()

SSO_ACCESS_COOKIE_NAME = "fip_access_token"
LOGIN_CHALLENGE_LIFETIME = timezone.timedelta(minutes=5)


def _requires_two_factor(user) -> bool:
    try:
        return bool(user.two_factor_auth.enabled)
    except TwoFactorAuth.DoesNotExist:
        return False


# ── 认证限流 ─────────────────────────────────────────────────────────
#
# 登录和验证码是整条链路上最容易被脚本打的两条路。密码可以暴力试，6 位验证码
# 可以穷举（100 万组合，而它本身就是登录凭据）。限流维度分两组：
#
# - **失败计数**（密码登录、验证码校验）：错了就记一次，记够就封一段时间。
#   账号维度和 IP 维度同时记 —— 只按账号限，换个账号就能无限试；只按 IP 限，
#   一个 NAT 出口的公司用户会被连坐。
# - **发送配额**（发短信、发邮件）：不看对错，只看发了多少条。防止换个号群发
#   短信轰炸和邮件轰炸。


def _too_many_requests(message: str, retry_after: int = 0):
    response = Response({'error': message}, status=status.HTTP_429_TOO_MANY_REQUESTS)
    if retry_after:
        response['Retry-After'] = str(int(retry_after))
    return response


def _password_login_keys(request, identifier: str):
    """密码登录的两个限流键：账号维度 + IP 维度。"""
    return (
        throttle_key('password_account', identifier or ''),
        throttle_key('password_ip', client_ip(request)),
    )


def _password_login_blocked(request, identifier: str):
    """任一维度已被封 → 返回该维度的判定，否则 None。"""
    account_key, ip_key = _password_login_keys(request, identifier)
    for scope, key in (
        (SCOPE_PASSWORD_ACCOUNT, account_key),
        (SCOPE_PASSWORD_IP, ip_key),
    ):
        decision = check(scope, key)
        if not decision.allowed:
            return decision
    return None


def _record_password_failure(request, identifier: str):
    """记一次密码失败 —— 账号维度和 IP 维度都记。

    两个维度都要记，哪怕账号维度已经封了：账号被封的那一次同样是"这个 IP 在
    试密码"的事实，漏记会让 IP 维度永远差几次才拦得住。
    """
    account_key, ip_key = _password_login_keys(request, identifier)
    account = record_failure(
        SCOPE_PASSWORD_ACCOUNT,
        account_key,
        limit=limit_of('PASSWORD_ACCOUNT_FAILURES', 5),
        window_seconds=limit_of('PASSWORD_ACCOUNT_WINDOW_SECONDS', 15 * 60),
        block_seconds=limit_of('PASSWORD_ACCOUNT_BLOCK_SECONDS', 15 * 60),
    )
    ip = record_failure(
        SCOPE_PASSWORD_IP,
        ip_key,
        limit=limit_of('PASSWORD_IP_FAILURES', 20),
        window_seconds=limit_of('PASSWORD_IP_WINDOW_SECONDS', 15 * 60),
        block_seconds=limit_of('PASSWORD_IP_BLOCK_SECONDS', 15 * 60),
    )
    return account if not account.allowed else ip


def _clear_password_failures(request, identifier: str) -> None:
    """登录成功 —— 清掉失败计数，别让一次误输把用户锁在门外。"""
    account_key, ip_key = _password_login_keys(request, identifier)
    reset(SCOPE_PASSWORD_ACCOUNT, account_key)
    reset(SCOPE_PASSWORD_IP, ip_key)


def _code_error_response(verification: CodeVerification, invalid_message: str):
    """把验证码校验结果翻译成响应。

    "验证码不对"（400）和"试太多了"（429）对用户是两件完全不同的事 ——
    混成一个 400 会让人一直重试，而重试正是我们要拦的。
    """
    if verification.reason == CODE_LOCKED:
        return _too_many_requests('验证码尝试次数过多,请稍后再试', verification.retry_after)
    if verification.reason == CODE_EXHAUSTED:
        return _too_many_requests('验证码尝试次数过多,请重新获取验证码', 60)
    return Response({'error': invalid_message}, status=status.HTTP_400_BAD_REQUEST)


def _send_quota_guard(request, *, kind: str):
    """按来源 IP 占用发送配额。返回 None 表示放行。"""
    ip = client_ip(request)
    if kind == 'sms':
        scopes = (
            (SCOPE_SMS_SEND_IP_MINUTE, limit_of('SMS_IP_PER_MINUTE', 3), 60,
             '短信发送过于频繁,请稍后再试'),
            (SCOPE_SMS_SEND_IP_HOUR, limit_of('SMS_IP_PER_HOUR', 10), 3600,
             '短信发送过于频繁,请稍后再试'),
        )
    else:
        scopes = (
            (SCOPE_EMAIL_SEND_IP_MINUTE, limit_of('EMAIL_IP_PER_MINUTE', 3), 60,
             '邮件发送过于频繁,请稍后再试'),
            (SCOPE_EMAIL_SEND_IP_HOUR, limit_of('EMAIL_IP_PER_HOUR', 10), 3600,
             '邮件发送过于频繁,请稍后再试'),
        )

    for scope, limit, window, message in scopes:
        decision = reserve(
            scope, throttle_key('ip', ip), limit=limit, window_seconds=window,
        )
        if not decision.allowed:
            return _too_many_requests(message, decision.retry_after or window)
    return None


# ── 判断留痕的公共入口 ────────────────────────────────────────────────
#
# 频控、唯一性这类判定没有候选池 —— 判据是「计数 vs 上限」或「有没有撞上」，
# 不是「从几个选项里选一个」。所以 candidates 显式为空数组（候选池为 0），
# 不是漏填 —— 契约层要求键始终在。


def _mask_phone(phone: str) -> str:
    """手机号留痕只留头尾 —— 判断表是新表，别把完整号码再抄一份进去。"""
    phone = phone or ''
    return f'{phone[:3]}****{phone[-4:]}' if len(phone) >= 7 else phone


def _mask_email(email: str) -> str:
    email = email or ''
    return f'{email[:2]}***{email[-6:]}' if len(email) > 8 else email


def _record_threshold_gate(
    *, point, branch, subject_type, subject_id, summary, used=None, limit=None,
    constraints=None, rejected_reason=None, principal_user=None, action_type=None,
    tenant=None,
):
    """阈值闸判定的留痕（无候选池）。"""
    from audit.judgement import record_decision

    gate_constraints = list(constraints or [])
    if used is not None:
        gate_constraints.append(f'已占用 {used}')
    if limit is not None:
        gate_constraints.append(f'上限 {limit}')

    record_decision(
        point=point,
        branch=branch,
        subject_type=subject_type,
        subject_id=subject_id,
        tenant=tenant,
        action_type=action_type,
        summary=summary,
        rejected_reason=rejected_reason,
        candidates=[],
        tradeoffs=[],
        constraints=gate_constraints,
        principal_user=principal_user,
    )


def _record_uscc_uniqueness(request, branch, *, uscc, holders, rejected_reason=None):
    """统一社会信用代码唯一性判定的留痕。

    候选池是「已经占用这个代码的工作空间」—— 撞上了就是撞上了，
    不因为代码格式像什么就放过。
    """
    from audit.judgement import candidate, record_decision

    candidates = [
        candidate(
            tid, f'已占用该代码的工作空间「{name}」', selected=False,
            attributes={'tenant_id': tid},
        )
        for tid, name in holders
    ]

    record_decision(
        point='enterprise_uscc_uniqueness',
        branch=branch,
        subject_type='enterprise_uscc',
        subject_id=uscc,
        action_ref=f'uscc:{uscc}',
        action_type='account.register_enterprise',
        summary=(
            f'统一社会信用代码 {uscc} 未被占用'
            if branch == 'ALLOW'
            else f'统一社会信用代码 {uscc} 已被占用'
        ),
        rejected_reason=rejected_reason,
        candidates=candidates,
        tradeoffs=[],
        constraints=[
            '统一社会信用代码全局唯一',
            '比较前统一转大写',
        ],
        principal_type='service',
        principal_id='account.registration',
    )


def _record_deletion_state(request, branch, *, rejected_reason=None, pool=None, chosen=None):
    """注销状态判定的留痕。

    候选池是这个人的注销申请记录 —— 判定问的是
    「该沿用哪一条 / 能不能再开一条」。
    """
    from audit.judgement import candidate, record_decision

    pool = pool or []
    candidates = [
        candidate(
            r.pk, f'注销申请（{r.status}）',
            selected=(chosen is not None and r.pk == chosen.pk),
            attributes={'status': r.status, 'requested_at': r.requested_at.isoformat()},
        )
        for r in pool
    ]
    if chosen is not None and not any(r.pk == chosen.pk for r in pool):
        candidates.append(candidate(
            chosen.pk, f'新建注销申请（{chosen.status}）', selected=True,
            attributes={'status': chosen.status, 'requested_at': chosen.requested_at.isoformat()},
        ))

    record_decision(
        point='account_deletion_state',
        branch=branch,
        subject_type='account_deletion_request',
        subject_id=(chosen.pk if chosen is not None else
                    (pool[0].pk if pool else request.user.pk)),
        action_ref=f"user:{request.user.pk}",
        action_type='account.deletion',
        summary=(
            f'注销申请状态判定：{branch}'
            + (f'，沿用申请 {chosen.pk}' if chosen is not None else '')
        ),
        rejected_reason=rejected_reason,
        candidates=candidates,
        tradeoffs=[],
        constraints=[
            '在途状态：pending / approved / completed',
            'completed 之后不允许再开新申请',
        ],
        principal_user=request.user,
    )


def _find_user_by_phone(phone: str):
    """按手机号找活跃账号。

    两种绑定方式都认:
    1. username 就是手机号 —— 早期"手机号注册"流程建出来的账号;
    2. AccountProfile.phone —— 账号 username 是别的值(admin 等),单独绑了手机号。
    """
    user = User.objects.filter(username=phone, is_active=True).first()
    if user is not None:
        return user
    return User.objects.filter(profile__phone=phone, is_active=True).first()


def _bind_phone(user, phone: str) -> None:
    """把手机号写进账号档案,供短信验证码登录使用。"""
    from .models import AccountProfile
    profile, _ = AccountProfile.objects.get_or_create(user=user)
    if profile.phone and profile.phone != phone:
        raise ValueError('该账号已绑定其它手机号')
    profile.phone = phone
    profile.save(update_fields=['phone'])


def _registration_identifier_conflict(phone: str, email: str):
    """注册时的账号标识冲突检查，返回错误文案（没冲突就返回 None）。

    两个坑：

    1. **手机号可能已经被绑在别的账号上。** ``AccountProfile.phone`` 是唯一列，
       而 username 不一定是手机号（admin 后台建的账号 username 是 admin@fipai.cn）。
       注册时直接建档会撞唯一约束 → IntegrityError → HTTP 500。
    2. **邮箱不唯一。** ``User.email`` 没有唯一约束，两个账号可以共用一个邮箱；
       而登录是按邮箱解析用户的（``union(username, email)``），
       于是后注册的那个账号**永远登不进去** —— 用户以为注册成功了，
       密码也对，但每次登录都落到另一个账号上。

    所以注册前要自己查一遍，把这两件事变成明确的 400。
    """
    from .models import AccountProfile

    if phone:
        bound = AccountProfile.objects.filter(phone=phone).select_related('user').first()
        if bound is not None:
            return '该手机号已绑定其它账号，请直接登录或联系客服找回'
    if email:
        exists = User.objects.filter(email__iexact=email).exists()
        if exists:
            return '该邮箱已注册，请直接登录'
    return None


def _login_challenge_response(user) -> Response:
    _, bearer = LoginChallenge.create_for_user(
        user, lifetime=LOGIN_CHALLENGE_LIFETIME
    )
    return Response(
        {
            "requires_2fa": True,
            "challenge": bearer,
            "expires_in": int(LOGIN_CHALLENGE_LIFETIME.total_seconds()),
        },
        status=status.HTTP_202_ACCEPTED,
    )


SSO_REFRESH_COOKIE_NAME = "fip_refresh_token"


def _sso_cookie_domain(request) -> Optional[str]:
    """
    Use a shared cookie for all *.fipai.cn hosts in prod, but avoid setting an
    invalid Domain in local/dev environments.
    """
    try:
        host = request.get_host()  # Django HttpRequest
    except Exception:
        host = getattr(getattr(request, "_request", None), "get_host", lambda: "")()
    host = (host or "").split(":")[0].lower()
    if host.endswith("fipai.cn"):
        return ".fipai.cn"
    return None


def _cookie_secure(request) -> bool:
    try:
        return bool(request.is_secure())
    except Exception:
        req = getattr(request, "_request", None)
        return bool(getattr(req, "is_secure", lambda: False)())


def _forwarded_https(request) -> bool:
    try:
        xf_proto = request.META.get("HTTP_X_FORWARDED_PROTO", "")
        if isinstance(xf_proto, str) and xf_proto.lower().startswith("https"):
            return True
        xf_ssl = request.META.get("HTTP_X_FORWARDED_SSL", "")
        if isinstance(xf_ssl, str) and xf_ssl.lower() == "on":
            return True
    except Exception:
        pass
    return False


def _set_sso_cookies(request, response: Response, access: Optional[str], refresh: Optional[str]) -> None:
    if not access and not refresh:
        return

    domain = _sso_cookie_domain(request)
    secure = _cookie_secure(request) or _forwarded_https(request)
    samesite = "Lax"

    access_lifetime = settings.SIMPLE_JWT.get("ACCESS_TOKEN_LIFETIME")
    refresh_lifetime = settings.SIMPLE_JWT.get("REFRESH_TOKEN_LIFETIME")
    access_max_age = int(access_lifetime.total_seconds()) if access_lifetime else 3600
    refresh_max_age = int(refresh_lifetime.total_seconds()) if refresh_lifetime else 7 * 86400

    if access:
        response.set_cookie(
            SSO_ACCESS_COOKIE_NAME,
            access,
            max_age=access_max_age,
            httponly=True,
            secure=secure,
            samesite=samesite,
            domain=domain,
            path="/",
        )
    if refresh:
        response.set_cookie(
            SSO_REFRESH_COOKIE_NAME,
            refresh,
            max_age=refresh_max_age,
            httponly=True,
            secure=secure,
            samesite=samesite,
            domain=domain,
            path="/",
        )


def _clear_sso_cookies(request, response: Response) -> None:
    domain = _sso_cookie_domain(request)
    response.delete_cookie(SSO_ACCESS_COOKIE_NAME, domain=domain, path="/")
    response.delete_cookie(SSO_REFRESH_COOKIE_NAME, domain=domain, path="/")


def add_custom_token_claims(refresh_token, user, tenant_id=None):
    """Backward-compatible entry point backed by centralized JWT helpers."""
    from .jwt import add_custom_token_claims as apply_claims

    return apply_claims(refresh_token, user, tenant_id=tenant_id)


# =============================================================================
# 手机号注册/登录
# =============================================================================

class SendCodeView(generics.GenericAPIView):
    """
    发送短信验证码: POST /api/auth/send-code/
    Body: { "phone": "13800000000", "purpose": "register|login" }
    """
    permission_classes = [AllowAny]
    serializer_class = SendCodeSerializer

    def post(self, request):
        serializer = SendCodeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        phone = serializer.validated_data['phone']
        purpose = serializer.validated_data['purpose']

        # 登录场景先确认这个手机号确实绑着某个活跃账号。
        # 不校验的话会白花一条短信,用户收到码也登不进去(线上踩过)。
        if purpose == 'login' and _find_user_by_phone(phone) is None:
            return Response(
                {'error': '该手机号未绑定账号，请改用密码登录或先注册'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 检查每天发送次数限制
        today_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        today_count = SMSCode.objects.filter(
            phone=phone,
            created_at__gte=today_start,
        ).count()

        if today_count >= SMS_DAILY_LIMIT:
            _record_threshold_gate(
                point='sms_daily_limit',
                branch='REJECT_DAILY_LIMIT',
                subject_type='sms_phone',
                subject_id=_mask_phone(phone),
                summary=f'手机号 {_mask_phone(phone)} 当日发送次数已用完（{today_count}/{SMS_DAILY_LIMIT}）',
                used=today_count,
                limit=SMS_DAILY_LIMIT,
                constraints=[f'用途 {purpose}', '窗口：UTC 自然日'],
                rejected_reason=f'当日发送次数已达上限 {SMS_DAILY_LIMIT}',
                action_type='auth.send_code',
            )
            return Response(
                {'error': f'该手机号今天发送次数已用完（{SMS_DAILY_LIMIT}次）'},
                status=status.HTTP_429_TOO_MANY_REQUESTS
            )

        # 按来源 IP 占发送配额 —— 防止换个手机号群发短信（轰炸 + 短信费）。
        # 上面的每日额度只按手机号算，换个号就绕过去了。
        quota = _send_quota_guard(request, kind='sms')
        if quota is not None:
            return quota

        # 单手机号每分钟的额度 —— 用户手滑连点两下不该收到两条短信。
        phone_decision = reserve(
            SCOPE_SMS_SEND_PHONE_MINUTE,
            throttle_key('phone', phone),
            limit=limit_of('SMS_PHONE_PER_MINUTE', 1),
            window_seconds=60,
        )
        if not phone_decision.allowed:
            return _too_many_requests('验证码发送过于频繁,请稍后再试', 60)

        # 生成验证码
        code = generate_code()

        # 保存验证码记录
        sms_code = SMSCode.objects.create(
            phone=phone,
            code=code,
            purpose=purpose,
            expires_at=timezone.now() + timezone.timedelta(minutes=SMS_CODE_EXPIRE_MINUTES),
        )

        _record_threshold_gate(
            point='sms_daily_limit',
            branch='ALLOW',
            subject_type='sms_phone',
            subject_id=_mask_phone(phone),
            summary=f'手机号 {_mask_phone(phone)} 当日发送计数 {today_count + 1}/{SMS_DAILY_LIMIT}',
            used=today_count + 1,
            limit=SMS_DAILY_LIMIT,
            constraints=[f'用途 {purpose}', '窗口：UTC 自然日'],
            action_type='auth.send_code',
        )

        # 发送短信
        sms_client = get_sms_client()
        result = sms_client.send_code(phone, purpose, code)

        if result.get('code') == 0:
            return Response({'ok': True})

        # 没发出去的验证码必须删掉,否则数据库里留着一条永远没人收到的码,
        # 5 分钟内是有效的登录凭据(6 位数字,可爆破)。
        sms_code.delete()

        if result.get('code') == 2:
            return Response(
                {'error': '短信通道未配置，请使用密码登录'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(
            {'error': f'短信发送失败: {result.get("message")}'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


class RegisterPhoneView(generics.GenericAPIView):
    """
    手机号注册: POST /api/auth/register/phone/
    Body: { "phone": "13800000000", "code": "123456", "password": "xxx" }
    """
    permission_classes = [AllowAny]
    serializer_class = RegisterPhoneSerializer

    def post(self, request):
        serializer = RegisterPhoneSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        phone = serializer.validated_data['phone']
        code = serializer.validated_data['code']
        password = serializer.validated_data['password']

        # 验证验证码（带尝试次数记账 —— 6 位码被猜中一次就是一次登录）
        verification = verify_code(phone, code, 'register', by_phone=True)
        if not verification.ok:
            return _code_error_response(verification, '验证码无效或已过期')

        # 检查手机号是否已注册
        if User.objects.filter(username=phone).exists():
            return Response({'error': '该手机号已注册'}, status=status.HTTP_400_BAD_REQUEST)

        # 创建用户
        user = User.objects.create_user(
            username=phone,  # 用手机号作为 username
            password=password,
        )

        # 账号档案里也记一份手机号,后续改用其它 username 登录时短信通道仍可用
        AccountProfile.objects.get_or_create(
            user=user,
            defaults={'account_type': 'personal', 'phone': phone},
        )

        # 生成 JWT
        from .jwt import issue_token_pair

        access, refresh = issue_token_pair(user)
        record_audit(
            'register',
            request,
            user=user,
            resource_type='User',
            resource_id=user.pk,
            details={'method': 'phone'},
        )
        response = Response({
            'access': access,
            'refresh': refresh,
        }, status=status.HTTP_201_CREATED)
        _set_sso_cookies(request, response, access, refresh)
        return response


class LoginPhoneView(generics.GenericAPIView):
    """手机号第一因子登录；启用 2FA 时只返回一次性 challenge。"""
    permission_classes = [AllowAny]
    serializer_class = LoginPhoneSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        phone = serializer.validated_data['phone']
        code = serializer.validated_data['code']

        access = refresh = None
        challenge_response = None
        verification = verify_code(phone, code, 'login', by_phone=True)
        if not verification.ok:
            return _code_error_response(verification, '登录凭据无效')

        with transaction.atomic():
            # A valid one-time SMS is consumed even if the account is unavailable.
            user = _find_user_by_phone(phone)
            if user is None:
                return Response(
                    {'error': '登录凭据无效'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if _requires_two_factor(user):
                challenge_response = _login_challenge_response(user)
            else:
                from .jwt import issue_token_pair
                access, refresh = issue_token_pair(user)

        if challenge_response is not None:
            return challenge_response
        record_audit(
            'login',
            request,
            user=user,
            resource_type='User',
            resource_id=user.pk,
            details={'method': 'phone'},
        )
        response = Response({'access': access, 'refresh': refresh})
        _set_sso_cookies(request, response, access, refresh)
        return response


# =============================================================================
# 原有邮箱注册视图（保留但暂时禁用）
# =============================================================================

class RegisterView(generics.CreateAPIView):
    """
    注册（邮箱）: POST /api/auth/register/
    注意: 手机号注册请使用 /api/auth/register/phone/
    """
    queryset = User.objects.all()
    serializer_class = RegisterSerializer
    permission_classes = [AllowAny]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        record_audit(
            'register',
            request,
            user=user,
            resource_type='User',
            resource_id=user.pk,
            details={'method': 'email'},
        )
        return Response(
            {'message': '注册成功', 'user_id': user.pk},
            status=status.HTTP_201_CREATED,
        )


# =============================================================================
# 登录（密码）
# =============================================================================

@method_decorator(csrf_exempt, name='dispatch')
class LoginView(generics.GenericAPIView):
    """密码第一因子登录；任何 JWT 都只在完整认证后签发。

    csrf_exempt 是为了让来自 SPA / App 的客户端表单可以直接登录（这些场景
    没有 CSRF token，因为它们把 token 存在前端 storage 而不是 cookie）。
    风险面：登录 CSRF —— 攻击者诱导受害者提交登录表单，把自己的账号换成攻击者
    的账号（受害者后续的请求都打给攻击者账号）。

    缓解：要求非空 Origin / Referer，且不在 ``DJANGO_CSRF_TRUSTED_ORIGINS`` 之列
    的请求直接拒绝。浏览器触发的合法登录都会带 Origin header；纯 curl 攻击
    也可以伪造 Origin，但需要受害者先在自己的浏览器执行一次登录动作（攻击面
    大幅缩窄）。JWT 与 cookie 都会签发，但若你担心登录 CSRF，可以只接纯 token
    客户端、把 SSO cookie 留给另一个带 CSRF 的端点去设置。
    """
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        # Origin / Referer gate: 浏览器原生登录会带 Origin，纯 API 客户端调用
        # 通常由 SPA 设过 Origin 头，而不会绕过 CSRF token 校验。直接拒掉
        # 任何无法证明来源的请求 —— 这把 csrf_exempt 的窗口从"任意来源"缩
        # 到"必须带 Origin"。任何走 cookie 的攻击者无法再诱导受害者登录。
        origin = request.META.get('HTTP_ORIGIN') or request.META.get('HTTP_REFERER')
        if not origin:
            return Response(
                {'error': 'Missing Origin/Referer'},
                status=status.HTTP_403_FORBIDDEN,
            )

        identifier = request.data.get('username')
        password = request.data.get('password')

        # 限流：账号维度和 IP 维度，任一被封就拒。
        blocked = _password_login_blocked(request, identifier or '')
        if blocked is not None:
            return _too_many_requests('登录尝试过于频繁,请稍后再试', blocked.retry_after)

        user = None
        if identifier and password:
            user = authenticate(request=request, username=identifier, password=password)
            if user is None:
                # Preserve the documented email-login behavior without changing errors.
                email_user = User.objects.filter(email=identifier).only('username').first()
                if email_user is not None:
                    user = authenticate(
                        request=request,
                        username=email_user.username,
                        password=password,
                    )
        if user is None or not user.is_active:
            _record_password_failure(request, identifier or '')
            return Response(
                {'error': '登录凭据无效'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if _requires_two_factor(user):
            return _login_challenge_response(user)

        from .jwt import issue_token_pair
        access, refresh = issue_token_pair(user)
        _clear_password_failures(request, identifier or '')
        record_audit(
            'login',
            request,
            user=user,
            resource_type='User',
            resource_id=user.pk,
            details={'method': 'password'},
        )
        response = Response({'access': access, 'refresh': refresh})
        _set_sso_cookies(request, response, access, refresh)
        return response


# =============================================================================
# 用户信息
# =============================================================================

class TenantListView(generics.GenericAPIView):
    """List every tenant for which the current user has an active membership."""
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def get(self, request):
        from .jwt import build_tenant_summary, get_active_tenant_memberships

        memberships = get_active_tenant_memberships(request.user)
        return Response([build_tenant_summary(membership) for membership in memberships])


class TenantSwitchView(generics.GenericAPIView):
    """Issue a fresh token pair scoped to an authorized tenant membership."""
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]
    serializer_class = TenantSwitchSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tenant_id = serializer.validated_data["tenant_id"]

        from .jwt import (
            build_tenant_claims,
            get_active_tenant_membership,
            issue_token_pair,
        )

        membership = get_active_tenant_membership(request.user, tenant_id=tenant_id)
        if membership is None:
            # Deliberately identical for missing and unauthorized tenant IDs.
            return Response(
                {"error": "租户不存在或无权访问"},
                status=status.HTTP_404_NOT_FOUND,
            )

        with transaction.atomic():
            from .models import AuthSession

            source_session = (
                AuthSession.objects.select_for_update()
                .filter(
                    sid=request.auth.get("sid"),
                    user=request.user,
                    revoked_at__isnull=True,
                    expires_at__gt=timezone.now(),
                )
                .first()
            )
            if source_session is None:
                raise AuthenticationFailed("Token is invalid or expired.")

            source_session.revoked_at = timezone.now()
            source_session.revoked_reason = "tenant_switched"
            source_session.save(
                update_fields=["revoked_at", "revoked_reason", "updated_at"]
            )
            access, refresh = issue_token_pair(
                request.user, tenant_id=membership.tenant_id
            )

        claims = build_tenant_claims(request.user, tenant_id=membership.tenant_id)
        response = Response({"access": access, "refresh": refresh, **claims})
        _set_sso_cookies(request, response, access, refresh)
        return response


class UserView(generics.RetrieveAPIView):
    """获取当前用户信息：GET /api/auth/me/（需 JWT）"""
    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def get_object(self):
        return self.request.user


class CookieTokenRefreshView(TokenRefreshView):
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        data = {}
        try:
            if getattr(request, "data", None):
                data = dict(request.data)
        except Exception:
            data = {}

        # Allow cookie-only refresh: if client didn't provide refresh token in body,
        # try reading it from HttpOnly cookie.
        if not data.get("refresh"):
            cookie_refresh = request.COOKIES.get(SSO_REFRESH_COOKIE_NAME)
            if cookie_refresh:
                data["refresh"] = cookie_refresh

        serializer = self.get_serializer(data=data)
        try:
            serializer.is_valid(raise_exception=True)
        except Exception as e:
            return Response(
                {'error': 'Token is invalid or expired'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        response = Response(serializer.validated_data, status=status.HTTP_200_OK)

        access = serializer.validated_data.get("access")
        refresh = serializer.validated_data.get("refresh")  # usually absent unless rotate enabled
        _set_sso_cookies(request, response, access, refresh)

        return response


class LogoutView(generics.GenericAPIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        data = request.data if getattr(request, "data", None) else {}
        refresh_candidates = [
            data.get("refresh"),
            request.COOKIES.get(SSO_REFRESH_COOKIE_NAME),
        ]

        authorization = request.META.get("HTTP_AUTHORIZATION", "")
        parts = authorization.split()
        header_access = (
            parts[1]
            if len(parts) == 2 and parts[0].lower() == "bearer"
            else None
        )
        access_candidates = [
            data.get("access"),
            header_access,
            request.COOKIES.get(SSO_ACCESS_COOKIE_NAME),
        ]

        # Try every distinct credential. A malformed/stale cookie must not
        # prevent a valid body/header token from revoking its server-side family.
        from .jwt import (
            resolve_session_user_ids,
            revoke_auth_session_from_access_token,
            revoke_auth_session_from_token,
        )

        distinct_refreshes = list(dict.fromkeys(filter(None, refresh_candidates)))
        distinct_accesses = list(dict.fromkeys(filter(None, access_candidates)))

        # 登出端点本身不认证，「谁登出的」只能从被撤销的服务端会话反查。
        revoked_user_ids = resolve_session_user_ids(distinct_refreshes + distinct_accesses)

        for raw_refresh in distinct_refreshes:
            revoke_auth_session_from_token(raw_refresh, reason="logout")
        for raw_access in distinct_accesses:
            revoke_auth_session_from_access_token(raw_access, reason="logout")

        if revoked_user_ids:
            record_audit(
                'logout',
                request,
                user=User.objects.filter(pk__in=revoked_user_ids).first(),
                resource_type='User',
                resource_id=sorted(revoked_user_ids)[0],
                details={'session_count': len(revoked_user_ids)},
            )

        response = Response({"ok": True})
        _clear_sso_cookies(request, response)
        return response


class SubscriptionView(generics.RetrieveAPIView):
    """获取当前用户订阅信息：GET /api/auth/subscription/（需 JWT）"""
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def retrieve(self, request, *args, **kwargs):
        # 只看真正还生效的订阅。
        # 全项目没有任何代码把 status 置成 'expired'，过期订阅永远停在 'active' ——
        # 只按 status 过滤就会把 30 天前就到期的那条报成「活跃」，
        # 而同一时刻 /api/subscriptions/active/ 又说它不在了，前后端自相矛盾。
        subs = Subscription.objects.filter(
            user=request.user,
            status='active',
            end_date__gt=timezone.now(),
        )
        # 而且只按**当前工作空间**算。这个端点报的是「当前订阅」——
        # 一个人在 A、B 两家公司各买了一个产品，这里原来只按 user 过滤，
        # 跨工作空间按到期时间取「最晚的那条」→ 在 B 公司的人看到的是
        # A 公司的产品和金额（DecisionOps「设置 → 计费 → 当前订阅」的数据源）。
        latest_sub = scope_to_workspace(
            subs, request, user=request.user
        ).select_related('plan').order_by('-end_date').first()

        if not latest_sub:
            return Response({
                'plan_name': '免费版',
                'plan_slug': 'free',
                'billing_cycle': '',
                'amount': '0',
                'status': 'inactive',
                'current_period_end': None,
            })

        return Response({
            'plan_name': latest_sub.plan.name,
            'plan_slug': latest_sub.plan.tier,
            'billing_cycle': latest_sub.plan.period,
            'amount': str(latest_sub.plan.price),
            'status': 'active',
            'current_period_end': latest_sub.end_date.isoformat() if latest_sub.end_date else None,
        })


class OrderListView(generics.ListAPIView):
    """获取用户订单列表：GET /api/auth/orders/（需 JWT）"""
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def list(self, request, *args, **kwargs):
        # 账单历史同样按**当前工作空间**收窄：这个列表显示在当前工作空间的
        # 计费页里，每一行只有套餐名和金额、没有工作空间标签 ——
        # 不收窄的话，A 公司的订单会出现在 B 公司的账单历史里。
        payments = scope_to_workspace(
            PaymentTransaction.objects.filter(user=request.user),
            request,
            user=request.user,
            related_prefix='subscription__',
        ).select_related('subscription__plan').order_by('-created_at')

        orders = [{
            'id': p.id,
            'order_no': p.out_trade_no,
            'plan_name': p.subscription.plan.name if p.subscription else '',
            'amount': str(p.amount),
            'payment_method': p.gateway,
            'status': p.status,
            'created_at': p.created_at.isoformat(),
        } for p in payments]

        return Response(orders)


class ProfileUpdateView(generics.UpdateAPIView):
    """更新个人资料：PATCH /api/auth/profile/（需 JWT）"""
    serializer_class = ProfileUpdateSerializer
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def get_object(self):
        return self.request.user

    def update(self, request, *args, **kwargs):
        user = self.request.user
        serializer = ProfileUpdateSerializer(user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        changed = []
        for field in ('first_name', 'email'):
            if field in serializer.validated_data:
                setattr(user, field, serializer.validated_data[field])
                changed.append(field)
        if changed:
            user.save(update_fields=changed)
        if changed:
            record_audit(
                'profile_update',
                request,
                user=user,
                resource_type='User',
                resource_id=user.pk,
                details={'fields': changed},
            )
        return Response(UserSerializer(user, context={'request': request}).data)


class PasswordChangeView(generics.CreateAPIView):
    """修改密码：POST /api/auth/password/（需 JWT）"""
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def create(self, request, *args, **kwargs):
        old_password = request.data.get('old_password')
        new_password = request.data.get('new_password')

        if not old_password or not new_password:
            return Response(
                {'detail': '请提供旧密码和新密码'},
                status=status.HTTP_400_BAD_REQUEST
            )

        user = request.user
        if not user.check_password(old_password):
            return Response(
                {'detail': '旧密码不正确'},
                status=status.HTTP_400_BAD_REQUEST
            )

        user.set_password(new_password)
        user.save()

        from .jwt import revoke_all_auth_sessions
        revoke_all_auth_sessions(user, reason='password_changed')
        record_audit(
            'password_change',
            request,
            user=user,
            resource_type='User',
            resource_id=user.pk,
        )
        response = Response({'detail': '密码修改成功'})
        _clear_sso_cookies(request, response)
        return response


# =============================================================================
# Two-Factor Authentication (2FA)
# =============================================================================

class TwoFactorAuthSetupView(generics.GenericAPIView):
    """
    启用 2FA: POST /api/auth/2fa/setup/
    返回 TOTP secret 和 provisioning URI 用于生成 QR 码
    """
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def post(self, request):
        user = request.user

        # 检查是否已设置过 2FA（secret 存在表示已经配置过）
        tfa = TwoFactorAuth.objects.filter(user=user, secret__isnull=False).exclude(secret='').first()

        if tfa and tfa.enabled:
            return Response(
                {'error': '2FA 已经启用，如需重新设置请先禁用'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if tfa and tfa.secret and not tfa.enabled:
            return Response(
                {'error': '2FA 正在等待验证，如需重新设置请先取消'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 创建或获取 2FA 配置
        tfa, created = TwoFactorAuth.objects.get_or_create(user=user)

        # 生成新的 TOTP secret
        secret = totp_service.generate_totp_secret()
        backup_codes = totp_service.generate_backup_codes()

        # Encrypt the TOTP seed with the active secret-managed key. Backup
        # codes remain one-way SHA-256 hashes because they never need recovery.
        tfa.set_totp_secret(secret)
        tfa.backup_codes = [totp_service.hash_backup_code(code) for code in backup_codes]
        tfa.enabled = False  # 初始设置为未启用，等待验证第一个代码
        tfa.method = 'totp'
        tfa.save()

        # 生成 QR code URI
        provisioning_uri = totp_service.get_totp_provisioning_uri(secret, user.username)

        return Response({
            'secret': secret,
            'provisioning_uri': provisioning_uri,
            'backup_codes': backup_codes,  # 仅在此刻返回明文，之后不再返回
        }, status=status.HTTP_201_CREATED)


class TwoFactorAuthVerifyView(generics.GenericAPIView):
    """Verify enrollment for an authenticated user or a one-time login challenge."""
    permission_classes = [AllowAny]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    @staticmethod
    def _invalid_response():
        return Response(
            {'error': '验证失败'}, status=status.HTTP_400_BAD_REQUEST
        )

    def post(self, request):
        code = request.data.get('code')
        if not isinstance(code, str) or not code:
            return self._invalid_response()

        bearer = request.data.get('challenge')
        if request.user.is_authenticated and not bearer:
            with transaction.atomic():
                tfa = (
                    TwoFactorAuth.objects.select_for_update()
                    .filter(user=request.user, enabled=False)
                    .first()
                )
                if not tfa or not tfa.secret:
                    return self._invalid_response()
                try:
                    valid = totp_service.verify_totp(tfa.get_totp_secret(), code)
                except Exception:
                    valid = False
                if not valid:
                    return self._invalid_response()
                tfa.enabled = True
                tfa.save(update_fields=['enabled', 'updated_at'])
                from .jwt import revoke_all_auth_sessions
                revoke_all_auth_sessions(request.user, reason='2fa_enabled')
                record_audit(
                    '2fa_enable',
                    request,
                    user=request.user,
                    resource_type='TwoFactorAuth',
                    resource_id=tfa.pk,
                    details={'method': tfa.method},
                )

            response = Response({'ok': True, 'message': '2FA 启用成功'})
            _clear_sso_cookies(request, response)
            return response

        # A caller must never be able to select the account by user_id.
        if 'user_id' in request.data:
            return self._invalid_response()
        if not isinstance(bearer, str) or not bearer:
            return self._invalid_response()

        challenge_hash = LoginChallenge.hash_bearer(bearer)
        access = refresh = None
        used_backup = False
        with transaction.atomic():
            challenge = (
                LoginChallenge.objects.select_for_update()
                .select_related('user')
                .filter(challenge_hash=challenge_hash)
                .first()
            )
            now = timezone.now()
            if (
                challenge is None
                or challenge.used_at is not None
                or challenge.expires_at <= now
            ):
                self._record_two_factor_decision(
                    request, 'REJECT_CHALLENGE_INVALID',
                    rejected_reason='challenge 不存在、已用或已过期',
                    challenge=challenge,
                )
                return self._invalid_response()

            if challenge.attempts >= LoginChallenge.MAX_ATTEMPTS:
                self._record_two_factor_decision(
                    request, 'REJECT_LOCKED_OUT',
                    rejected_reason=(
                        f'已试 {challenge.attempts} 次，达到上限 {LoginChallenge.MAX_ATTEMPTS}'
                    ),
                    challenge=challenge,
                )
                return self._invalid_response()

            user = challenge.user
            tfa = (
                TwoFactorAuth.objects.select_for_update()
                .filter(user=user, enabled=True)
                .first()
            )
            if not user.is_active or tfa is None or not tfa.secret:
                challenge.attempts += 1
                challenge.save(update_fields=['attempts'])
                self._record_two_factor_decision(
                    request, 'REJECT_NO_TFA',
                    rejected_reason='账号不可用或二次因子未启用',
                    challenge=challenge,
                )
                return self._invalid_response()

            try:
                valid_totp = totp_service.verify_totp(tfa.get_totp_secret(), code)
            except Exception:
                valid_totp = False
            valid_backup = False
            backup_index = None
            if not valid_totp:
                valid_backup, backup_index = totp_service.verify_backup_code(
                    tfa.backup_codes, code
                )
            if not valid_totp and not valid_backup:
                challenge.attempts += 1
                challenge.save(update_fields=['attempts'])
                self._record_two_factor_decision(
                    request, 'REJECT_INVALID_CODE',
                    rejected_reason='验证码不匹配',
                    challenge=challenge,
                )
                return self._invalid_response()

            if valid_backup:
                tfa.backup_codes = totp_service.remove_used_backup_code(
                    tfa.backup_codes, backup_index
                )
                tfa.save(update_fields=['backup_codes', 'updated_at'])
                used_backup = True
            challenge.used_at = now
            challenge.save(update_fields=['used_at'])

            self._record_two_factor_decision(
                request, 'ALLOW', challenge=challenge,
                summary_extra='（使用备用码）' if used_backup else '',
            )

            from .jwt import issue_token_pair
            access, refresh = issue_token_pair(user)

        response_data = {
            'ok': True,
            'verified': True,
            'access': access,
            'refresh': refresh,
        }
        if used_backup:
            response_data['used_backup'] = True
        response = Response(response_data)
        _set_sso_cookies(request, response, access, refresh)
        return response


    def _record_two_factor_decision(
            self, request, branch, *, rejected_reason=None, challenge=None, summary_extra='',
        ):
            """二次因子验证判定的留痕。

            候选池为空：判据是「尝试次数 vs 上限」和「验证码是否匹配」，
            不是从几个选项里选一个。
            """
            from audit.judgement import record_decision

            attempts = getattr(challenge, 'attempts', None)
            user = getattr(challenge, 'user', None)

            record_decision(
                point='two_factor_lockout',
                branch=branch,
                subject_type='login_challenge',
                subject_id=getattr(challenge, 'pk', 'unknown'),
                action_ref=f"login_challenge:{getattr(challenge, 'pk', '')}",
                action_type='auth.two_factor_verify',
                summary=(
                    f'二次因子验证通过{summary_extra}'
                    if branch == 'ALLOW'
                    else f'二次因子验证拒绝：{rejected_reason}'
                ),
                rejected_reason=rejected_reason,
                candidates=[],
                tradeoffs=[],
                constraints=[
                    f'最大尝试次数 {LoginChallenge.MAX_ATTEMPTS}',
                    f'已尝试次数 {attempts if attempts is not None else "（无 challenge）"}',
                    '因子顺序：totp → 备用码',
                ],
                principal_user=user,
            )


class TwoFactorAuthDisableView(generics.GenericAPIView):
    """
    禁用 2FA: POST /api/auth/2fa/disable/
    需要验证密码
    """
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def post(self, request):
        user = request.user
        password = request.data.get('password')

        if not password:
            return Response({'error': '请提供密码'}, status=status.HTTP_400_BAD_REQUEST)

        if not user.check_password(password):
            return Response({'error': '密码错误'}, status=status.HTTP_400_BAD_REQUEST)

        tfa = TwoFactorAuth.objects.filter(user=user).first()
        if not tfa or not tfa.enabled:
            return Response({'error': '2FA 未启用'}, status=status.HTTP_400_BAD_REQUEST)

        tfa.enabled = False
        tfa.secret = ''
        tfa.backup_codes = []
        tfa.save()

        from .jwt import revoke_all_auth_sessions
        revoke_all_auth_sessions(user, reason='2fa_disabled')
        record_audit(
            '2fa_disable',
            request,
            user=user,
            resource_type='TwoFactorAuth',
            resource_id=tfa.pk,
        )
        response = Response({'ok': True, 'message': '2FA 已禁用'})
        _clear_sso_cookies(request, response)
        return response


class TwoFactorAuthStatusView(generics.GenericAPIView):
    """
    查询 2FA 状态: GET /api/auth/2fa/status/
    """
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def get(self, request):
        user = request.user
        tfa = TwoFactorAuth.objects.filter(user=user).first()

        if not tfa or not tfa.enabled:
            return Response({
                'enabled': False,
                'method': None,
                'backup_codes_remaining': 0,
            })

        return Response({
            'enabled': True,
            'method': tfa.method,
            'backup_codes_remaining': len(tfa.backup_codes),
        })


# =============================================================================
# Account Deletion
# =============================================================================

class AccountDeletionRequestView(generics.GenericAPIView):
    """
    提交账户注销申请: POST /api/account/request-deletion/
    """
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def post(self, request):
        user = request.user
        reason = request.data.get('reason', '')

        # 检查是否已有在途的注销申请。
        # 只看 pending 不够：approved 还没确认、completed 已经注销过，
        # 这两种状态下再开一条新申请都是在制造重复记录。
        existing_requests = list(
            AccountDeletionRequest.objects.filter(
                user=user,
                status__in=('pending', 'approved', 'completed')
            ).order_by('-requested_at')
        )
        existing = existing_requests[0] if existing_requests else None

        if existing:
            if existing.status == 'completed':
                message = '账户已注销'
                branch = 'REJECT_ALREADY_DELETED'
            else:
                message = '已有待处理的注销申请，请等待处理完成'
                branch = 'REJECT_EXISTING_REQUEST'
            _record_deletion_state(
                request, branch, rejected_reason=message,
                pool=existing_requests, chosen=None,
            )
            return Response(
                {'error': message},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 创建注销申请
        deletion_request = AccountDeletionRequest.objects.create(
            user=user,
            reason=reason,
            status='pending'
        )

        _record_deletion_state(
            request, 'ALLOW_NEW_REQUEST',
            pool=existing_requests, chosen=deletion_request,
        )

        return Response({
            'ok': True,
            'request_id': deletion_request.id,
            'status': deletion_request.status,
            'requested_at': deletion_request.requested_at.isoformat(),
        }, status=status.HTTP_201_CREATED)


class AccountDeletionStatusView(generics.GenericAPIView):
    """
    查询注销状态: GET /api/account/deletion-status/
    """
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def get(self, request):
        user = request.user
        deletion_request = AccountDeletionRequest.objects.filter(
            user=user
        ).order_by('-requested_at').first()

        if not deletion_request:
            return Response({
                'has_request': False,
            })

        return Response({
            'has_request': True,
            'request_id': deletion_request.id,
            'status': deletion_request.status,
            'reason': deletion_request.reason,
            'requested_at': deletion_request.requested_at.isoformat(),
            'processed_at': deletion_request.processed_at.isoformat() if deletion_request.processed_at else None,
            'data_anonymized': deletion_request.data_anonymized,
        })


class AccountDeleteConfirmView(generics.GenericAPIView):
    """
    确认注销（需验证密码）: DELETE /api/account/
    执行数据匿名化
    """
    permission_classes = [IsAuthenticated]
    authentication_classes = [CookieOrHeaderJWTAuthentication]

    def delete(self, request):
        user = request.user
        password = request.data.get('password')

        if not password:
            return Response({'error': '请提供密码以确认注销'}, status=status.HTTP_400_BAD_REQUEST)

        if not user.check_password(password):
            return Response({'error': '密码错误'}, status=status.HTTP_400_BAD_REQUEST)

        # 复用最近一条注销申请，而不是再开一条新的。
        # 以前 get_or_create(status='pending') 碰上已完成的申请会重新开一条，
        # 于是同一个账号被反复注销、反复匿名化，审计里也留下一串重复记录。
        request_pool = list(
            AccountDeletionRequest.objects.filter(user=user).order_by('-requested_at')
        )
        deletion_request = request_pool[0] if request_pool else None

        if deletion_request is None:
            deletion_request = AccountDeletionRequest.objects.create(
                user=user,
                reason='用户主动注销',
                status='pending'
            )
            _record_deletion_state(
                request, 'ALLOW_NEW_REQUEST',
                pool=request_pool, chosen=deletion_request,
            )
        elif deletion_request.status == 'completed':
            _record_deletion_state(
                request, 'REJECT_ALREADY_DELETED',
                rejected_reason='账户已注销',
                pool=request_pool, chosen=None,
            )
            return Response(
                {'error': '账户已注销'},
                status=status.HTTP_400_BAD_REQUEST
            )
        elif deletion_request.status == 'rejected':
            # 被驳回过 = 用户重新申请，应该是一条新记录，不是把旧的翻出来。
            deletion_request = AccountDeletionRequest.objects.create(
                user=user,
                reason=request.data.get('reason') or deletion_request.reason or '用户主动注销',
                status='pending'
            )
            _record_deletion_state(
                request, 'ALLOW_NEW_AFTER_REJECTED',
                pool=request_pool, chosen=deletion_request,
            )
        else:
            _record_deletion_state(
                request, 'ALLOW_REUSE_PENDING',
                pool=request_pool, chosen=deletion_request,
            )

        # 执行数据匿名化
        # 1. 保留租户和订阅记录（审计需要）
        # 2. 匿名化用户个人信息
        user.username = f"deleted_user_{user.id}_{timezone.now().strftime('%Y%m%d%H%M%S')}"
        user.email = f"deleted_{user.id}@anonymized.local"
        user.first_name = ''
        user.last_name = ''
        user.is_active = False

        # 档案里的个人信息同样要清。
        # 以前只清了 User 上的字段，AccountProfile 里的真名、头像、手机号、
        # 微信标识全都留着 —— 而且 display_name 会被 build_tenant_claims
        # 写进每一个 JWT，等于「注销」之后真名还在继续对外发。
        profile = AccountProfile.objects.filter(user=user).first()
        if profile is not None:
            profile.display_name = ''
            profile.avatar_url = ''
            profile.phone = None
            profile.wechat_unionid = ''
            profile.wechat_openid = ''
            profile.region = ''
            profile.save(update_fields=[
                'display_name', 'avatar_url', 'phone',
                'wechat_unionid', 'wechat_openid', 'region', 'updated_at',
            ])

        # 成员关系也要断：人已经注销了，成员列表里还挂着一个 active 成员是假的。
        # 与「移除成员」端点同一语义（置 disabled 而不是删行），保留关系本身供审计追溯。
        TeamMember.objects.filter(user=user, status='active').update(status='disabled')

        # 他名下的工作空间要交给还在的人 ——
        # Tenant.owner 是个已经注销的人指着的话，剩下的人里没人能接任
        # （授予 owner 只有 owner 能做），这个租户就永久没人能管了。
        from teams.services import handover_tenant_ownership
        for tenant, successor in handover_tenant_ownership(user):
            record_audit(
                'tenant_owner_handover',
                request,
                tenant=tenant,
                resource_type='Tenant',
                resource_id=tenant.pk,
                details={
                    'reason': 'account_deletion',
                    'new_owner_user_id': successor.id if successor else None,
                    'tenant_suspended': successor is None,
                },
            )

        # 如果有 2FA，禁用它
        TwoFactorAuth.objects.filter(user=user).delete()

        user.save()

        # 会话也一并撤销 —— 人已经不在了，会话表里不该还挂着「活跃」。
        from .jwt import revoke_all_auth_sessions
        revoke_all_auth_sessions(user, reason='account_deletion')

        # 更新注销申请状态
        deletion_request.status = 'completed'
        deletion_request.processed_at = timezone.now()
        deletion_request.data_anonymized = True
        deletion_request.anonymized_at = timezone.now()
        deletion_request.save()

        # 审计里不写邮箱等个人信息 —— 注销的意义就是把 PII 清掉，
        # 留在这里等于白注销。
        record_audit(
            'account_deletion',
            request,
            user=user,
            resource_type='User',
            resource_id=user.pk,
            details={'reason': deletion_request.reason},
        )

        # 清除 SSO cookies
        response = Response({'ok': True, 'message': '账户已注销'})
        _clear_sso_cookies(request, response)
        return response


# =============================================================================
# Phase 9 — 个人/企业注册 + 邮箱登录 + 微信扫码登录 + 邮箱验证码
# =============================================================================

import secrets
import logging

logger = logging.getLogger(__name__)


def _resolve_register_identifier(phone: str, email: str) -> str:
    """Pick the unique identifier used for the User.username column."""
    if phone:
        return phone
    return email.lower()


def _require_code(identifier_value: str, code: str, purpose: str, *, by_phone: bool):
    """校验验证码；失败时给出拒绝响应，通过返回 None。

    验证码不对（400）和试太多了（429）是两件不同的事，提示必须分开 ——
    混成一个 400 会让用户一直重试，而重试正是要拦的。
    """
    verification = verify_code(identifier_value, code, purpose, by_phone=by_phone)
    if not verification.ok:
        message = '验证码无效或已过期' if purpose == 'register' else '登录凭据无效'
        return _code_error_response(verification, message)
    return None


def _build_personal_tenant(user, display_name: str) -> Tenant:
    """Create a personal workspace tenant and an owner TeamMember."""
    slug = f"personal-{user.id}-{secrets.token_hex(3)}"
    tenant = Tenant.objects.create(
        name=f"{display_name} 的个人空间",
        slug=slug,
        owner=user,
        status='trial',
        type='personal',
        max_users=2,
        max_api_calls=2000,
    )
    TeamMember.objects.create(tenant=tenant, user=user, role='owner', status='active')
    return tenant


class SendEmailCodeView(generics.GenericAPIView):
    """发送邮箱 6 位验证码：POST /api/auth/send-email-code/

    Body: { email, purpose: 'register'|'login' }
    限速：同一邮箱每小时最多 EMAIL_CODE_HOURLY_LIMIT 封。
    """
    permission_classes = [AllowAny]
    serializer_class = SendEmailCodeSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email'].strip().lower()
        purpose = serializer.validated_data['purpose']

        hourly_limit = getattr(settings, 'EMAIL_CODE_HOURLY_LIMIT', 5)
        one_hour_ago = timezone.now() - timezone.timedelta(hours=1)
        recent = SMSCode.objects.filter(
            email=email,
            purpose=purpose,
            created_at__gte=one_hour_ago,
        ).count()
        if recent >= hourly_limit:
            _record_threshold_gate(
                point='email_code_hourly_limit',
                branch='REJECT_HOURLY_LIMIT',
                subject_type='email',
                subject_id=_mask_email(email),
                summary=f'邮箱 {_mask_email(email)} 一小时内发送次数已用完（{recent}/{hourly_limit}）',
                used=recent,
                limit=hourly_limit,
                constraints=[f'用途 {purpose}', '窗口：滚动 1 小时'],
                rejected_reason=f'一小时内发送次数已达上限 {hourly_limit}',
                action_type='auth.send_email_code',
            )
            return Response(
                {'error': f'发送过于频繁,请 {60} 分钟后再试'},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        # 按来源 IP 占发送配额 —— 上面的额度只按邮箱算，换个邮箱就能群发
        # （邮件轰炸 + 落到别人邮箱里的验证码）。
        quota = _send_quota_guard(request, kind='email')
        if quota is not None:
            return quota

        code = generate_code()
        sms_code = SMSCode.objects.create(
            email=email,
            code=code,
            purpose=purpose,
            expires_at=timezone.now() + timezone.timedelta(minutes=SMS_CODE_EXPIRE_MINUTES),
        )

        _record_threshold_gate(
            point='email_code_hourly_limit',
            branch='ALLOW',
            subject_type='email',
            subject_id=_mask_email(email),
            summary=f'邮箱 {_mask_email(email)} 一小时内发送计数 {recent + 1}/{hourly_limit}',
            used=recent + 1,
            limit=hourly_limit,
            constraints=[f'用途 {purpose}', '窗口：滚动 1 小时'],
            action_type='auth.send_email_code',
        )

        masked = f"{email[:2]}***{email[-6:]}" if len(email) > 8 else email
        try:
            sent = send_mail(
                subject='【飞谱智能】您的验证码',
                message=f'您的验证码是: {code},{SMS_CODE_EXPIRE_MINUTES} 分钟内有效。如非本人操作请忽略。',
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[email],
                fail_silently=False,
            )
        except Exception as e:
            logger.exception("send_mail failed for %s", masked)
            sms_code.delete()
            return Response(
                {'error': f'邮件发送失败: {e}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # console backend 只把邮件打到进程日志，用户永远收不到。
        # 这种情况下不能回 ok，否则用户会一直等一封不存在的邮件。
        if is_console_email_backend() and not settings.DEBUG:
            sms_code.delete()
            logger.error(
                '[Email code] 邮件通道未配置（EMAIL_BACKEND=console），email=%s purpose=%s',
                masked, purpose,
            )
            return Response(
                {'error': '邮件通道未配置，请使用密码登录'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if settings.DEBUG:
            logger.info('[Email code] %s purpose=%s code=%s', masked, purpose, code)
        return Response({'ok': True, 'sent': sent})


class RegisterPersonalView(generics.GenericAPIView):
    """个人注册：POST /api/auth/register/personal/

    Body: { name, phone|email, code, password, tos_accepted:true }
    自动创建 personal tenant,签发 token 对。
    """
    permission_classes = [AllowAny]
    serializer_class = RegisterPersonalSerializer

    @transaction.atomic
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data

        phone = d.get('phone', '')
        email = d.get('email', '')
        identifier = _resolve_register_identifier(phone, email)
        by_phone = bool(phone)

        rejected = _require_code(
            phone or email, d['code'], purpose='register', by_phone=by_phone,
        )
        if rejected is not None:
            return rejected

        if User.objects.filter(username=identifier).exists():
            return Response(
                {'error': '该账号已注册,请直接登录'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 手机号可能已经绑在别的账号上（username 不一定是手机号），
        # 邮箱也必须唯一 —— 否则后注册的账号永远登不进去。
        conflict = _registration_identifier_conflict(phone, email)
        if conflict:
            return Response({'error': conflict}, status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.create_user(
            username=identifier,
            email=email,
            password=d['password'],
            first_name=d['name'][:30],
        )

        AccountProfile.objects.create(
            user=user,
            account_type='personal',
            phone=phone or None,
            display_name=d['name'],
            tos_accepted_at=timezone.now(),
        )
        tenant = _build_personal_tenant(user, d['name'])

        from .jwt import issue_token_pair

        access, refresh = issue_token_pair(user)
        record_audit(
            'register',
            request,
            user=user,
            tenant=tenant,
            resource_type='User',
            resource_id=user.pk,
            details={'account_type': 'personal'},
        )
        response = Response(
            {
                'access': access,
                'refresh': refresh,
                'account_type': 'personal',
                'tenant_id': tenant.id,
                'tenant_name': tenant.name,
            },
            status=status.HTTP_201_CREATED,
        )
        _set_sso_cookies(request, response, access, refresh)
        return response


class RegisterEnterpriseView(generics.GenericAPIView):
    """企业注册：POST /api/auth/register/enterprise/

    Body: { name, phone|email, code, password, tos_accepted,
            company_name, uscc, scale, industry, legal_representative? }
    """
    permission_classes = [AllowAny]
    serializer_class = RegisterEnterpriseSerializer

    @transaction.atomic
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data

        phone = d.get('phone', '')
        email = d.get('email', '')
        identifier = _resolve_register_identifier(phone, email)
        by_phone = bool(phone)

        rejected = _require_code(
            phone or email, d['code'], purpose='register', by_phone=by_phone,
        )
        if rejected is not None:
            return rejected

        if User.objects.filter(username=identifier).exists():
            return Response(
                {'error': '该账号已注册,请直接登录'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 手机号可能已经绑在别的账号上（username 不一定是手机号），
        # 邮箱也必须唯一 —— 否则后注册的账号永远登不进去。
        conflict = _registration_identifier_conflict(phone, email)
        if conflict:
            return Response({'error': conflict}, status=status.HTTP_400_BAD_REQUEST)

        uscc = d['uscc'].upper()
        uscc_holders = list(Tenant.objects.filter(uscc=uscc).values_list('id', 'name'))
        if uscc_holders:
            _record_uscc_uniqueness(
                request, 'REJECT_DUPLICATE_USCC', uscc=uscc, holders=uscc_holders,
                rejected_reason='该统一社会信用代码已注册',
            )
            return Response(
                {'error': '该统一社会信用代码已注册'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        _record_uscc_uniqueness(request, 'ALLOW', uscc=uscc, holders=uscc_holders)

        user = User.objects.create_user(
            username=identifier,
            email=email,
            password=d['password'],
            first_name=d['name'][:30],
        )

        AccountProfile.objects.create(
            user=user,
            account_type='enterprise',
            phone=phone or None,
            display_name=d['name'],
            tos_accepted_at=timezone.now(),
        )

        slug = f"ent-{uscc[-8:].lower()}"
        tenant = Tenant.objects.create(
            name=d['company_name'],
            slug=slug,
            owner=user,
            status='trial',
            type='enterprise',
            uscc=uscc,
            scale=d['scale'],
            industry=d['industry'],
            legal_representative=d.get('legal_representative', ''),
        )
        TeamMember.objects.create(tenant=tenant, user=user, role='owner', status='active')

        from .jwt import issue_token_pair

        access, refresh = issue_token_pair(user)
        record_audit(
            'register',
            request,
            user=user,
            tenant=tenant,
            resource_type='User',
            resource_id=user.pk,
            details={
                'account_type': 'enterprise',
                'company_name': d['company_name'],
            },
        )
        response = Response(
            {
                'access': access,
                'refresh': refresh,
                'account_type': 'enterprise',
                'tenant_id': tenant.id,
                'tenant_name': tenant.name,
                'company_name': d['company_name'],
            },
            status=status.HTTP_201_CREATED,
        )
        _set_sso_cookies(request, response, access, refresh)
        return response


class RegisterJoinView(generics.GenericAPIView):
    """加入已有公司：POST /api/auth/register/join/

    Body: { name, phone|email, code, password, tos_accepted, invite_code }
    注册即加入邀请方的租户 —— 不新建租户，也不用再填企业资质。
    """
    permission_classes = [AllowAny]
    serializer_class = RegisterJoinSerializer

    @transaction.atomic
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data

        phone = d.get('phone', '')
        email = d.get('email', '')
        identifier = _resolve_register_identifier(phone, email)
        by_phone = bool(phone)

        rejected = _require_code(
            phone or email, d['code'], purpose='register', by_phone=by_phone,
        )
        if rejected is not None:
            return rejected

        if User.objects.filter(username=identifier).exists():
            return Response(
                {'error': '该账号已注册,请直接登录'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 手机号可能已经绑在别的账号上（username 不一定是手机号），
        # 邮箱也必须唯一 —— 否则后注册的账号永远登不进去。
        conflict = _registration_identifier_conflict(phone, email)
        if conflict:
            return Response({'error': conflict}, status=status.HTTP_400_BAD_REQUEST)

        try:
            invitation = (
                Invitation.objects.select_for_update()
                .select_related('tenant', 'invited_by')
                .get(code=d['invite_code'])
            )
        except Invitation.DoesNotExist:
            return Response(
                {'error': '邀请码无效或已失效'},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            assert_invitation_joinable(invitation, email=email, phone=phone)
        except InvitationJoinError as exc:
            return Response({'error': exc.message}, status=exc.status_code)

        user = User.objects.create_user(
            username=identifier,
            email=email,
            password=d['password'],
            first_name=d['name'][:30],
        )

        AccountProfile.objects.create(
            user=user,
            account_type='enterprise',
            phone=phone or None,
            display_name=d['name'],
            tos_accepted_at=timezone.now(),
        )
        member = bind_invitation_member(invitation, user)

        from .jwt import issue_token_pair

        access, refresh = issue_token_pair(user)
        record_audit(
            'register',
            request,
            user=user,
            tenant=invitation.tenant,
            resource_type='User',
            resource_id=user.pk,
            details={
                'account_type': 'enterprise',
                'joined_via_invitation': True,
                'invitation_id': invitation.pk,
                'role': member.role,
            },
        )
        response = Response(
            {
                'access': access,
                'refresh': refresh,
                'account_type': 'enterprise',
                'tenant_id': invitation.tenant_id,
                'tenant_name': invitation.tenant.name,
                'role': member.role,
                'joined': True,
            },
            status=status.HTTP_201_CREATED,
        )
        _set_sso_cookies(request, response, access, refresh)
        return response


class LoginEmailView(generics.GenericAPIView):
    """邮箱密码登录：POST /api/auth/login/email/

    Body: { email, password }
    """
    permission_classes = [AllowAny]
    serializer_class = LoginEmailSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email'].strip().lower()
        password = serializer.validated_data['password']

        blocked = _password_login_blocked(request, email)
        if blocked is not None:
            return _too_many_requests('登录尝试过于频繁,请稍后再试', blocked.retry_after)

        # 用户可以用 email 或 username(手机号)登录
        user = (
            User.objects.filter(email__iexact=email)
            .union(User.objects.filter(username__iexact=email))
            .first()
        )

        if user is None or not user.check_password(password):
            _record_password_failure(request, email)
            return Response(
                {'error': '邮箱或密码错误'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not user.is_active:
            return Response(
                {'error': '账户已被停用'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if _requires_two_factor(user):
            return _login_challenge_response(user)

        from .jwt import issue_token_pair

        access, refresh = issue_token_pair(user)
        _clear_password_failures(request, email)
        record_audit(
            'login',
            request,
            user=user,
            resource_type='User',
            resource_id=user.pk,
            details={'method': 'email'},
        )
        response = Response({'access': access, 'refresh': refresh})
        _set_sso_cookies(request, response, access, refresh)
        return response


class WeChatLoginView(generics.GenericAPIView):
    """GET /api/auth/oauth/wechat/?redirect=<frontend_url>

    返回 JSON {authorize_url, configured};未配置时 authorize_url=None,前端降级。
    """
    permission_classes = [AllowAny]

    def get(self, request):
        oauth = WeChatOAuth()
        if not oauth.is_configured:
            return Response({
                'configured': False,
                'authorize_url': None,
                'message': '微信扫码登录尚未配置,敬请期待',
            })
        state = secrets.token_urlsafe(16)
        request.session['wechat_oauth_state'] = state
        redirect = request.query_params.get('redirect', 'https://fipai.cn/')
        request.session['wechat_oauth_redirect'] = redirect
        return Response({
            'configured': True,
            'authorize_url': oauth.build_authorize_url(state),
            'state': state,
        })


class WeChatOAuthCallbackView(generics.GenericAPIView):
    """GET /api/auth/oauth/wechat/callback/?code=...&state=...

    已绑定的 openid → 立即签 token 重定向回前端;未绑定 → 重定向带 wechat_openid
    让前端走「绑定/注册」流程。
    """
    permission_classes = [AllowAny]

    def get(self, request):
        code = request.query_params.get('code')
        state = request.query_params.get('state')
        expected = request.session.pop('wechat_oauth_state', None)
        redirect = request.session.pop('wechat_oauth_redirect', 'https://fipai.cn/')

        if not code or not expected or state != expected:
            return Response({'error': 'invalid state'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            token_info = WeChatOAuth().exchange_code(code)
        except WeChatOAuthError as e:
            return Response({'error': str(e)}, status=status.HTTP_502_BAD_GATEWAY)

        openid = token_info.get('openid', '')
        unionid = token_info.get('unionid', '')

        # 候选池：带这个 unionid 或 openid 的档案。
        # 判定问的是「这个微信身份对应哪个账号」—— 匹配不到就去绑定/注册，
        # 不自动开户（自动开户 = 谁都能凭空开出一个账号）。
        candidate_profiles = list(
            AccountProfile.objects.filter(
                Q(wechat_unionid=unionid) | Q(wechat_openid=openid)
            ).select_related('user')
        ) if (unionid or openid) else []

        profile = AccountProfile.objects.filter(
            Q(wechat_unionid=unionid) if unionid else Q(wechat_openid=openid)
        ).filter(
            Q(wechat_unionid=unionid) | Q(wechat_openid=openid)
        ).first() if (unionid or openid) else None

        if profile is None:
            self._record_wechat_identity(
                request, 'NO_MATCH', candidate_profiles, chosen=None,
                openid=openid, unionid=unionid,
            )
            params = urlencode({
                'wechat_openid': openid,
                'wechat_unionid': unionid or '',
                'next': redirect,
            })
            return HttpResponseRedirect(f"/login?from=wechat&{params}")

        matched_by = 'unionid' if (unionid and profile.wechat_unionid == unionid) else 'openid'
        self._record_wechat_identity(
            request, f'RESOLVED_BY_{matched_by.upper()}', candidate_profiles,
            chosen=profile, openid=openid, unionid=unionid,
        )

        user = profile.user
        from .jwt import issue_token_pair

        access, refresh = issue_token_pair(user)
        # 把 token 放到 URL fragment,前端用 useEffect 读取后调 useAuthStore().login()
        fragment = urlencode({'access': access, 'refresh': refresh or ''})
        return HttpResponseRedirect(f"{redirect}#{fragment}")

    def _record_wechat_identity(
        self, request, branch, candidate_profiles, *, chosen=None, openid='', unionid='',
    ):
        """微信身份解析判定的留痕。

        候选池是「带着这个 unionid 或 openid 的账号档案」——
        同一个微信身份理论上能撞上多个档案，取哪一个是被显式权衡掉的。
        """
        from audit.judgement import candidate, record_decision, tradeoff

        candidates = [
            candidate(
                p.pk, f'账号档案 #{p.pk}',
                selected=(chosen is not None and p.pk == chosen.pk),
                attributes={'user_id': p.user_id},
            )
            for p in candidate_profiles
        ]
        tradeoffs = []
        if chosen is not None and len(candidate_profiles) > 1:
            tradeoffs.append(tradeoff(
                dimension='identity_match',
                preferred=f'账号档案 #{chosen.pk}',
                rejected=[
                    f'账号档案 #{p.pk}' for p in candidate_profiles if p.pk != chosen.pk
                ],
                rationale='同一微信身份命中多条档案时取 id 最小的一条（Django first() 的确定性顺序）',
            ))

        record_decision(
            point='wechat_identity_resolution',
            branch=branch,
            subject_type='wechat_identity',
            subject_id=f"openid:{openid}" if openid else 'wechat_identity',
            action_ref='wechat:oauth_callback',
            action_type='auth.wechat_callback',
            summary=(
                f'微信身份解析：{branch}'
                + (f'，落到账号 #{chosen.user_id}' if chosen is not None else '，未匹配到账号')
            ),
            rejected_reason=None if chosen is not None else '没有账号带着这个微信标识',
            candidates=candidates,
            tradeoffs=tradeoffs,
            constraints=[
                '匹配顺序：优先 unionid，其次 openid',
                '匹配不到 → 去绑定/注册，不自动开户',
                f'候选池大小 {len(candidate_profiles)}',
            ],
            principal_type='service',
            principal_id='account.wechat_oauth',
        )
