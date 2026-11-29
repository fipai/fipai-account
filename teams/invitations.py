"""邀请校验与成员绑定。

「凭邀请码注册入伙」(POST /api/auth/register/join/) 与「登录后接受邀请」
(POST /api/teams/invitations/accept/) 必须遵守同一套规则 —— 同一张邀请在
两条路径上判定不一致的话，用户会遇到「注册时被拒、登录后却能进」这种怪事。
"""
from django.utils import timezone

from teams.models import Invitation, TeamMember
from tenants.eligibility import eligible_tenant_filters, is_tenant_eligible


class InvitationJoinError(Exception):
    """邀请此刻不可接受。status_code 对应要返回的 HTTP 状态码。

    ``branch`` 是判到的那个分支（哪个判据没过）—— 留痕要能答出
    「到底卡在哪一条」，只有一个错误文案答不出来。
    """

    def __init__(self, message: str, status_code: int = 400, branch: str = ''):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.branch = branch


def assert_invitation_joinable(invitation, *, email: str = '', phone: str = '', user=None):
    """校验邀请是否还能被接受，不满足则抛 InvitationJoinError。

    email / phone 是「本次注册用的联系方式」；user 传入时额外校验是否已是成员。
    必须在事务里调用（内部用了 select_for_update）。

    通过与拒绝都留一条判断痕 —— 六条判据里卡在哪一条，是留痕要回答的问题。
    """
    try:
        _check_invitation_joinable(invitation, email=email, phone=phone, user=user)
    except InvitationJoinError as exc:
        _record_joinability(invitation, exc.branch, rejected_reason=exc.message, user=user)
        raise
    _record_joinability(invitation, 'ALLOW', user=user)


def _check_invitation_joinable(invitation, *, email: str = '', phone: str = '', user=None):
    if invitation.status != 'pending':
        raise InvitationJoinError('邀请状态已变更，请刷新后重试', branch='REJECT_NOT_PENDING')
    if not is_tenant_eligible(invitation.tenant):
        raise InvitationJoinError('租户不可用', branch='REJECT_TENANT_UNAVAILABLE')
    if not TeamMember.objects.select_for_update().filter(
        tenant=invitation.tenant,
        user=invitation.invited_by,
        status='active',
        role__in=['owner', 'admin'],
        **eligible_tenant_filters(),
    ).exists():
        raise InvitationJoinError(
            '邀请人已无有效管理权限', status_code=403, branch='REJECT_INVITER_LOST_PRIVILEGE',
        )
    if invitation.is_expired:
        invitation.status = 'expired'
        invitation.save(update_fields=['status'])
        raise InvitationJoinError('邀请已过期', branch='REJECT_EXPIRED')
    # 只认在职成员：被移除过的人（软删除，status='disabled'）应该还能再回来。
    if user is not None and TeamMember.objects.filter(
        tenant=invitation.tenant,
        user=user,
        status='active',
    ).exists():
        raise InvitationJoinError('您已是该租户成员', branch='REJECT_ALREADY_MEMBER')
    if invitation.email and invitation.email.lower() != (email or '').lower():
        if user is None and not email:
            raise InvitationJoinError(
                '该邀请指定了邮箱，请用被邀请的邮箱注册',
                status_code=403, branch='REJECT_EMAIL_MISMATCH',
            )
        raise InvitationJoinError(
            '邀请邮箱与您注册的邮箱不一致', status_code=403, branch='REJECT_EMAIL_MISMATCH',
        )
    if invitation.phone and invitation.phone != (phone or ''):
        if user is None and not phone:
            raise InvitationJoinError(
                '该邀请指定了手机号，请用被邀请的手机号注册',
                status_code=403, branch='REJECT_PHONE_MISMATCH',
            )
        raise InvitationJoinError(
            '邀请手机号与您注册的手机号不一致', status_code=403, branch='REJECT_PHONE_MISMATCH',
        )


def _record_joinability(invitation, branch, *, rejected_reason=None, user=None) -> None:
    from audit.judgement import record_decision

    record_decision(
        point='invitation_joinability',
        branch=branch,
        subject_type='invitation',
        subject_id=invitation.pk,
        tenant=getattr(invitation, 'tenant', None),
        summary=(
            f'邀请 {invitation.code} 可以被接受'
            if branch == 'ALLOW'
            else f'邀请 {invitation.code} 不能被接受：{rejected_reason}'
        ),
        rejected_reason=rejected_reason,
        constraints=[
            f'邀请状态 {invitation.status}',
            f'邀请人 {invitation.invited_by_id} 仍须是在职 owner/admin',
        ],
        action_type='invitation.accept',
        basis_method='rule',
        principal_type='user' if user is not None else 'service',
        principal_id=getattr(user, 'pk', None) if user is not None else 'account.invitation',
        principal_display=getattr(user, 'username', None) if user is not None else None,
    )


def bind_invitation_member(invitation, user):
    """把 user 加进邀请方租户，并把邀请置为已接受。"""
    # 用 upsert 而不是 create —— 被移除过的成员行还在（软删除），
    # 直接 create 会撞 unique_together 报 500。
    from .services import upsert_membership

    member = upsert_membership(
        invitation.tenant,
        user,
        role=invitation.role,
        product_permissions=invitation.product_permissions,
        invited_by=invitation.invited_by,
    )
    invitation.status = 'accepted'
    invitation.accepted_at = timezone.now()
    invitation.save(update_fields=['status', 'accepted_at'])
    return member
