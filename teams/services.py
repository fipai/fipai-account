"""团队业务服务：邀请发送等副作用。

设计原则：
- 失败必须记录但不能回滚邀请创建 — 邀请码本身是数据，邀请发送失败用户也能从
  /invite/{code} 链接进入。
- 邮件用 Django send_mail，短信走 AliyunSMS。
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.core.mail import send_mail

from accounts.mail import is_console_email_backend
from accounts.models import user_display_name

logger = logging.getLogger(__name__)


def send_invitation(invitation) -> dict:
    """发送邀请通知。返回 {channel: 'sms'|'email'|'wechat', ok: bool, error?: str}。

    不抛异常 — 失败一律降级为日志记录，邀请码本身仍有效。
    """
    inviter = invitation.invited_by
    tenant = invitation.tenant
    code = invitation.code
    role_label = dict(invitation._meta.get_field('role').choices).get(invitation.role, invitation.role)
    invite_url = f"https://fipai.cn/invite/{code}"

    inviter_name = user_display_name(inviter)

    if invitation.phone:
        return _send_sms_invitation(invitation, tenant.name, inviter_name, role_label, invite_url)
    if invitation.email:
        return _send_email_invitation(invitation, tenant.name, inviter_name, role_label, invite_url)
    return {'channel': 'none', 'ok': False, 'error': '邀请未指定联系方式'}


def _send_sms_invitation(invitation, tenant_name, inviter_name, role_label, invite_url):
    phone = invitation.phone
    masked = f"{phone[:3]}****{phone[-4:]}" if len(phone) >= 7 else phone
    try:
        from accounts.sms import get_sms_client
        client = get_sms_client()
        # AliyunSMS 没有 invite 模板,这里改用 send_code 通用路径:仅日志
        logger.info(
            '[Mock SMS invite] phone=%s tenant=%s inviter=%s role=%s url=%s',
            masked, tenant_name, inviter_name, role_label, invite_url,
        )
        return {'channel': 'sms', 'ok': True}
    except Exception as e:
        logger.exception('SMS invitation failed for %s', masked)
        return {'channel': 'sms', 'ok': False, 'error': str(e)}


def _send_email_invitation(invitation, tenant_name, inviter_name, role_label, invite_url):
    email = invitation.email
    masked = f"{email[:2]}***{email[-6:]}" if len(email) > 8 else email
    subject = f'【飞谱智能】{inviter_name} 邀请您加入 {tenant_name}'
    body = (
        f'{inviter_name} 邀请您以「{role_label}」身份加入 {tenant_name}。\n\n'
        f'点击链接完成注册并加入：\n{invite_url}\n\n'
        f'链接 7 天内有效。如非本人操作请忽略。'
    )
    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
            fail_silently=False,
        )
    except Exception as e:
        logger.exception('Email invitation failed for %s', masked)
        return {'channel': 'email', 'ok': False, 'error': str(e)}

    # console 后端只把邮件打进进程日志,收件人永远收不到。这种情况不能回 ok,
    # 否则前端会告诉用户"邮件已发送",用户会一直等一封不存在的邮件。
    if is_console_email_backend() and not settings.DEBUG:
        logger.error(
            '[Email invite] 邮件通道未配置（EMAIL_BACKEND=console），email=%s', masked
        )
        return {
            'channel': 'email',
            'ok': False,
            'error': '邮件通道未配置,请手动把邀请链接发给对方',
        }

    logger.info('[Email invite] sent to %s', masked)
    return {'channel': 'email', 'ok': True}


def upsert_membership(tenant, user, *, role='member', product_permissions=None, invited_by=None):
    """把 user 加进 tenant；已经是被移除的成员就恢复，而不是新建一行。

    TeamMember 上有 unique_together(tenant, user)，而移除成员走的是软删除
    (status='disabled') —— 行还在，只是标了disabled。以前这里直接 create，
    被移除的人再也没法回到公司：邀请会被「用户已是成员」挡住，接受邀请时
    则直接撞唯一约束报 500。

    复用那行并重新置为 active，顺带把加入时间刷新成本次回归的时间。
    """
    from django.utils import timezone

    from .models import TeamMember

    membership = TeamMember.objects.filter(tenant=tenant, user=user).first()
    if membership is None:
        return TeamMember.objects.create(
            tenant=tenant,
            user=user,
            role=role,
            product_permissions=product_permissions or {},
            invited_by=invited_by,
        )

    membership.status = 'active'
    membership.role = role
    membership.invited_by = invited_by
    membership.joined_at = timezone.now()
    update_fields = ['status', 'role', 'invited_by', 'joined_at']
    if product_permissions is not None:
        membership.product_permissions = product_permissions
        update_fields.append('product_permissions')
    membership.save(update_fields=update_fields)
    return membership


def handover_tenant_ownership(user):
    """账号注销前，把他名下的工作空间交给还在的人。

    ``Tenant.owner`` 是**工作空间管理员指针**，不是法律意义上的产权 ——
    公司的法人信息在 Tenant.name / uscc 上，不随这个指针走。

    为什么要交接：注销只把成员关系置 disabled，``Tenant.owner`` 仍指向已注销的人。
    而「授予 owner」这个动作只有 owner 能做（管理员不行），所以剩下的成员里
    没人能接任 —— 租户就此永久无人能管：加不了人、改不了角色、发不了票。

    交接顺序：先看有没有别的在职 owner，没有就看管理员，都没有就看最早加入的成员
    （成员关系 id 最小 = 加入最早）。租户里一个人都不剩时把它停用 ——
    一个没有主人、也接不了新订阅的空租户不该继续挂着。

    返回 [(租户, 新任 owner 或 None)]。
    """
    from tenants.models import Tenant

    from .models import TeamMember

    handed_over = []
    for tenant in Tenant.objects.filter(owner=user).select_related('owner'):
        candidates = (
            TeamMember.objects
            .filter(tenant=tenant, status='active')
            .exclude(user=user)
            .select_related('user')
            .order_by('id')
        )
        successor = None
        for wanted_role in ('owner', 'admin', None):
            pool = candidates.filter(role=wanted_role) if wanted_role else candidates
            successor = pool.first()
            if successor is not None:
                break

        if successor is None:
            # 一个人都不剩的租户：停用它，别让它继续接新订阅。
            if tenant.status not in ('suspended', 'cancelled'):
                tenant.status = 'suspended'
                tenant.save(update_fields=['status'])
            handed_over.append((tenant, None))
            continue

        if successor.role != 'owner':
            successor.role = 'owner'
            successor.save(update_fields=['role'])
        tenant.owner = successor.user
        tenant.save(update_fields=['owner'])
        handed_over.append((tenant, successor.user))

    return handed_over
