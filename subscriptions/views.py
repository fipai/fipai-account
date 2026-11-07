"""
Subscriptions API Views
"""
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny

from .models import SubscriptionPlan, Subscription
from .serializers import (
    SubscriptionPlanSerializer,
    SubscriptionSerializer,
    SubscriptionCreateSerializer,
)
from audit.utils import record as record_audit
from fipai.mixins import WriteProtectedViewSet
from tenants.quota import sync_tenant_quota


class SubscriptionPlanViewSet(viewsets.ReadOnlyModelViewSet):
    """套餐列表"""
    queryset = SubscriptionPlan.objects.filter(is_active=True)
    serializer_class = SubscriptionPlanSerializer
    permission_classes = [AllowAny]

    def list(self, request, *args, **kwargs):
        # 按产品分组返回
        plans = self.get_queryset()
        data = {}
        for plan in plans:
            product = plan.product
            if product not in data:
                data[product] = {
                    'product': product,
                    'product_name': plan.get_product_display(),
                    'plans': []
                }
            data[product]['plans'].append(SubscriptionPlanSerializer(plan).data)
        return Response(list(data.values()))


class SubscriptionViewSet(WriteProtectedViewSet, viewsets.ModelViewSet):
    """用户订阅管理"""
    serializer_class = SubscriptionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # select_related 是必须的：序列化时 plan_detail 走 plan 外键、tenant_name 走 tenant 外键，
        # 不 JOIN 就是每行两次额外查询（实测 1 笔订阅 5 条查询、10 笔 23 条 = 3 + 2N）。
        # tenant 可空，Django 会用 LEFT JOIN，不影响「还没绑工作空间」的订阅照样显示。
        return Subscription.objects.filter(user=self.request.user).select_related('plan', 'tenant')

    def create(self, request, *args, **kwargs):
        """创建订阅"""
        serializer = SubscriptionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        plan_id = serializer.validated_data['plan_id']
        try:
            plan = SubscriptionPlan.objects.get(id=plan_id, is_active=True)
        except SubscriptionPlan.DoesNotExist:
            return Response({'error': '套餐不存在'}, status=status.HTTP_404_NOT_FOUND)

        # 锁住用户行：并发点「立即订阅」要串行。
        # 不锁的话两个请求会同时看到「没有待支付订阅」，各开一笔，
        # 于是同一笔订阅被下单两次、付款两次。
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=request.user.pk)

            # 「我有没有订阅这个产品」要按**当前工作空间**来问 ——
            # 产品权限本来就是按工作空间算的（get_membership_product_scopes
            # 按 tenant_id 取订阅）。一个人在 A 公司买了 DataCognis，
            # 不该导致他在 B 公司买不了同一个产品 —— 两家公司各自付费、各自可用。
            # 还没绑租户的那笔（付了钱没点「确认开通」）也要算进来：
            # 它就是当前工作空间的那笔，开通时会按请求里的租户上下文绑上去。
            current_tenant_id = None
            token = getattr(request, 'auth', None)
            if hasattr(token, 'get'):
                current_tenant_id = token.get('tenant_id')
            if current_tenant_id in (None, ''):
                tenant_scope = Q(tenant__isnull=True)
            else:
                tenant_scope = Q(tenant_id=current_tenant_id) | Q(tenant__isnull=True)

            # 检查是否已有相同产品的活跃订阅
            existing = Subscription.objects.filter(
                tenant_scope,
                user=request.user,
                plan__product=plan.product,
                status='active',
                end_date__gt=timezone.now()
            ).first()

            if existing:
                return Response(
                    {'error': f'您已有 {plan.get_product_display()} 的活跃订阅'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # 同一产品只留一笔待支付订阅。连点两次会开出两条 pending 订阅、
            # 两条支付订单，两条订单都能被付款 —— 用户付两次钱，我们只开通一次。
            pending = Subscription.objects.filter(
                tenant_scope,
                user=request.user,
                plan__product=plan.product,
                status='pending',
            ).order_by('-created_at').first()

            if pending is not None:
                if pending.plan_id == plan.id:
                    # 同一套餐：复用这一笔，前端拿到的还是同一个订阅去下单。
                    return Response(
                        SubscriptionSerializer(pending).data,
                        status=status.HTTP_200_OK,
                    )

                # 换套餐：只有在还没生成支付订单时才能换 —— 订单金额是按套餐算的，
                # 订单在飞的时候改套餐，钱和货就对不上了。
                has_live_order = pending.payment_transactions.filter(status='pending').exists()
                if has_live_order:
                    return Response(
                        {
                            'error': (
                                f'您有 {pending.plan.get_product_display()} 未完成的支付订单，'
                                '请先完成该订单后再更换套餐'
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                pending.plan = plan
                pending.save(update_fields=['plan', 'updated_at'])
                return Response(
                    SubscriptionSerializer(pending).data,
                    status=status.HTTP_200_OK,
                )

            # 创建待支付订阅
            subscription = Subscription.objects.create(
                user=request.user,
                plan=plan,
                status='pending'
            )

        record_audit(
            'subscription_create',
            request,
            resource_type='Subscription',
            resource_id=subscription.pk,
            details={
                'plan_id': plan.pk,
                'plan_name': plan.name,
                'product': plan.product,
            },
        )

        return Response(SubscriptionSerializer(subscription).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def activate(self, request, pk=None):
        """
        开通订阅并创建租户: POST /api/subscriptions/{id}/activate/
        Body: { "company_email": "user@company.com", "tenant_name": "我的公司" }
        """
        # 检查用户归属：只能操作自己的订阅
        try:
            subscription = Subscription.objects.get(pk=pk, user=request.user)
        except Subscription.DoesNotExist:
            return Response(
                {'error': '订阅不存在或无权操作'},
                status=status.HTTP_404_NOT_FOUND
            )

        # 检查状态：支付成功时 PaymentTransaction.mark_paid() 会把订阅直接置为
        # active（那是「钱已收」的事实），租户是这一步才建的。
        # 所以这里不能只认 pending —— 只认 pending 的话，用户付完钱点「确认开通」
        # 会被 400 挡回去，永远开不出租户。
        if subscription.status not in ('pending', 'active'):
            return Response(
                {'error': '订阅状态不是待开通'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 检查是否有已支付的 PaymentTransaction
        has_paid = subscription.payment_transactions.filter(status='paid').exists()
        if not has_paid:
            return Response(
                {'error': '该订阅尚未支付，无法开通'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 已经挂到租户上了 —— 重复调用返回同一个租户，不能再建一个。
        if subscription.tenant_id:
            tenant = subscription.tenant
            return Response({
                'tenant_id': tenant.id,
                'tenant_name': tenant.name,
                'subscription_id': subscription.id,
                'status': subscription.status,
                'message': '订阅已开通',
            })

        company_email = request.data.get('company_email')
        tenant_name = request.data.get('tenant_name')

        if not company_email or not tenant_name:
            return Response(
                {'error': 'company_email 和 tenant_name 是必填项'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 检查用户是否已有租户
        from teams.models import TeamMember
        # 租户本身也要是可用状态 —— 只看成员关系 status='active' 是不够的：
        # 已注销/已暂停的租户里，成员关系还是 active 的，但那是个死租户。
        # 订阅绑上去以后，签出来的 JWT 是 tenant_id=None、product_scopes=[]，
        # 用户付了钱却一个产品都进不去。
        from tenants.eligibility import eligible_tenant_filters
        memberships = (
            TeamMember.objects.filter(
                user=request.user,
                status='active',
                **eligible_tenant_filters()
            ).select_related('tenant').order_by('id')
        )

        # 绑到哪个工作空间：优先用**当前请求的租户上下文**（JWT claim），
        # 而不是「最早加入的那个」。
        # 差别在多工作空间的人身上：他可能先加入了 A，后来自己开了 B，
        # 现在人在 B 里点「确认开通」。按最早成员关系绑，钱落在 A ——
        # 而产品权限是按订阅所在租户算的（get_membership_product_scopes），
        # 于是他在 B 里付了钱，B 里却没有这个产品，进不去。
        request_tenant_id = None
        token = getattr(request, 'auth', None)
        if hasattr(token, 'get'):
            request_tenant_id = token.get('tenant_id')
        if request_tenant_id not in (None, ''):
            scoped = memberships.filter(tenant_id=request_tenant_id).first()
            # 令牌里的租户可能已经失效（成员关系被停用了）——
            # 那就退回最早的那个，而不是给他凭空建一个新公司。
            if scoped is not None:
                existing_membership = scoped
            else:
                existing_membership = memberships.first()
        else:
            existing_membership = memberships.first()

        if existing_membership:
            # 用户已有租户：绑定订阅后再激活，确保租户级 JWT scopes 可见。
            with transaction.atomic():
                subscription.tenant = existing_membership.tenant
                if subscription.status == 'pending':
                    subscription.activate()
                else:
                    subscription.save(update_fields=['tenant'])
                # 买的席位要真的落到租户上，否则加人的时候还按旧上限拦。
                sync_tenant_quota(existing_membership.tenant)
            return Response({
                'tenant_id': existing_membership.tenant_id,
                'tenant_name': existing_membership.tenant.name,
                'subscription_id': subscription.id,
                'status': 'active',
                'message': '订阅已开通（用户已有租户）'
            })

        # 创建租户 - slug 需要唯一
        from tenants.models import Tenant
        import secrets
        base_slug = tenant_name.lower().replace(' ', '-')[:50]
        slug = base_slug
        while Tenant.objects.filter(slug=slug).exists():
            slug = f"{base_slug[:47]}-{secrets.token_hex(3)}"

        # 建租户、建 owner、激活订阅必须是一笔 —— 中途失败不能留下
        # 一个没有订阅的孤儿租户和一个仍然 pending 的订阅。
        with transaction.atomic():
            tenant = Tenant.objects.create(
                name=tenant_name,
                slug=slug,
                owner=request.user,
                status='active',
                current_plan=subscription.plan.name,
                # 套餐买多少席就是多少席，不是模型默认的 5。
                max_users=subscription.plan.max_users,
                max_api_calls=subscription.plan.max_api_calls,
            )

            # 创建团队成员（owner）
            TeamMember.objects.create(
                tenant=tenant,
                user=request.user,
                role='owner',
                status='active',
            )

            # 更新用户邮箱为公司邮箱
            if company_email and not request.user.email:
                request.user.email = company_email
                request.user.save(update_fields=['email'])

            # 激活订阅并关联租户
            subscription.tenant = tenant
            if subscription.status == 'pending':
                subscription.activate()
            else:
                subscription.save(update_fields=['tenant'])

            # 租户可能还有别的有效订阅，一并算进配额。
            sync_tenant_quota(tenant)

        return Response({
            'tenant_id': tenant.id,
            'tenant_name': tenant.name,
            'subscription_id': subscription.id,
            'status': 'active',
        })

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """取消订阅"""
        subscription = self.get_object()
        if subscription.status != 'active':
            return Response({'error': '订阅未生效，无法取消'}, status=status.HTTP_400_BAD_REQUEST)

        subscription.cancel()
        record_audit(
            'subscription_cancel',
            request,
            resource_type='Subscription',
            resource_id=subscription.pk,
            details={'plan_name': subscription.plan.name},
        )
        return Response({'message': '订阅已取消'})

    @action(detail=False, methods=['get'])
    def active(self, request):
        """获取用户所有活跃订阅"""
        subscriptions = self.get_queryset().filter(
            status='active',
            end_date__gt=timezone.now()
        )
        return Response(SubscriptionSerializer(subscriptions, many=True).data)
