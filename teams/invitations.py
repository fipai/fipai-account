"""邀请校验与成员绑定。

「凭邀请码注册入伙」(POST /api/auth/register/join/) 与「登录后接受邀请」
(POST /api/teams/invitations/accept/) 必须遵守同一套规则 —— 同一张邀请在
两条路径上判定不一致的话，用户会遇到「注册时被拒、登录后却能进」这种怪事。
"""
from django.utils import timezone

from teams.models import Invitation, TeamMember
from tenants.eligibility import eligible_tenant_filters, is_tenant_eligible


class InvitationJoinError(Exception):
    """邀请此刻不可接受。status_code 对应要返回的 HTTP 状态码。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def assert_invitation_joinable(invitation, *, email: str = '', phone: str = '', user=None):
    """校验邀请是否还能被接受，不满足则抛 InvitationJoinError。

    email / phone 是「本次注册用的联系方式」；user 传入时额外校验是否已是成员。
    必须在事务里调用（内部用了 select_for_update）。
    """
    if invitation.status != 'pending':
        raise InvitationJoinError('邀请状态已变更，请刷新后重试')
    if not is_tenant_eligible(invitation.tenant):
        raise InvitationJoinError('租户不可用')
    if not TeamMember.objects.select_for_update().filter(
        tenant=invitation.tenant,
        user=invitation.invited_by,
        status='active',
        role__in=['owner', 'admin'],
        **eligible_tenant_filters(),
    ).exists():
        raise InvitationJoinError('邀请人已无有效管理权限', status_code=403)
    if invitation.is_expired:
        invitation.status = 'expired'
        invitation.save(update_fields=['status'])
        raise InvitationJoinError('邀请已过期')
    # 只认在职成员：被移除过的人（软删除，status='disabled'）应该还能再回来。
    if user is not None and TeamMember.objects.filter(
        tenant=invitation.tenant,
        user=user,
        status='active',
    ).exists():
        raise InvitationJoinError('您已是该租户成员')
    if invitation.email and invitation.email.lower() != (email or '').lower():
        if user is None and not email:
            raise InvitationJoinError('该邀请指定了邮箱，请用被邀请的邮箱注册', status_code=403)
        raise InvitationJoinError('邀请邮箱与您注册的邮箱不一致', status_code=403)
    if invitation.phone and invitation.phone != (phone or ''):
        if user is None and not phone:
            raise InvitationJoinError('该邀请指定了手机号，请用被邀请的手机号注册', status_code=403)
        raise InvitationJoinError('邀请手机号与您注册的手机号不一致', status_code=403)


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
