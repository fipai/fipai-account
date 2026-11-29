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
from fipai.tenancy import (
    current_workspace_membership,
    workspace_claim,
    workspace_q,
    workspace_q_of,
    workspace_tenant,
)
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
        #
        # 这个列表**故意不按工作空间收窄**：门户的
        # 「另有 N 笔订阅属于其它工作空间」提示就靠它算
        # （04UnifiedPortal/src/shared/utils/subscriptions.ts）。
        # 它返回的也只是请求者自己的订阅，不是越权。
        # 需要收窄的地方用 _workspace_queryset()。
        return Subscription.objects.filter(user=self.request.user).select_related('plan', 'tenant')

    def _workspace_queryset(self):
        """按**当前工作空间**收窄的订阅。

        写操作（取消、开通）与「当前订阅」这类读口径必须落在一个地方，
        所以走 fipai/tenancy.py 的统一判定，而不是各写各的过滤条件。

        写路径比读路径更严：定不下当前工作空间时，只允许操作
        「还没绑工作空间」的那笔 —— 写必须有明确落点。
        """
        return (
            Subscription.objects.filter(user=self.request.user)
            .filter(workspace_q(self.request, self.request.user))
            .select_related('plan', 'tenant')
        )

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
            #
            # 口径统一走 fipai/tenancy.py —— 这里原来自己读了一遍 JWT 的
            # tenant_id claim，跟激活、订阅列表那几处的判定各写各的，
            # 迟早漂移出一套新口径。
            membership = current_workspace_membership(request, request.user)
            workspace = membership.tenant if membership is not None else None
            tenant_scope = workspace_q_of(membership)

            # 检查是否已有相同产品的活跃订阅
            existing = Subscription.objects.filter(
                tenant_scope,
                user=request.user,
                plan__product=plan.product,
                status='active',
                end_date__gt=timezone.now()
            ).first()

            if existing:
                self._record_dedup_decision(
                    request,
                    branch='REJECT_ACTIVE_EXISTS',
                    plan=plan,
                    existing=existing,
                    rejected_reason=f'已有 {plan.get_product_display()} 的活跃订阅',
                    tenant=existing.tenant or workspace,
                )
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
                    self._record_dedup_decision(
                        request,
                        branch='REUSE_SAME_PLAN',
                        plan=plan,
                        pending=pending,
                        chosen=pending,
                        tenant=pending.tenant or workspace,
                    )
                    return Response(
                        SubscriptionSerializer(pending).data,
                        status=status.HTTP_200_OK,
                    )

                # 换套餐：只有在还没生成支付订单时才能换 —— 订单金额是按套餐算的，
                # 订单在飞的时候改套餐，钱和货就对不上了。
                has_live_order = pending.payment_transactions.filter(status='pending').exists()
                if has_live_order:
                    self._record_dedup_decision(
                        request,
                        branch='REJECT_LIVE_ORDER',
                        plan=plan,
                        pending=pending,
                        rejected_reason='有未完成的支付订单',
                        tenant=pending.tenant or workspace,
                    )
                    return Response(
                        {
                            'error': (
                                f'您有 {pending.plan.get_product_display()} 未完成的支付订单，'
                                '请先完成该订单后再更换套餐'
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                previous_plan_name = pending.plan.name
                pending.plan = plan
                pending.save(update_fields=['plan', 'updated_at'])
                self._record_dedup_decision(
                    request,
                    branch='SWITCH_PLAN',
                    plan=plan,
                    pending=pending,
                    chosen=pending,
                    previous_plan_name=previous_plan_name,
                    tenant=pending.tenant or workspace,
                )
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

            self._record_dedup_decision(
                request,
                branch='CREATE_NEW',
                plan=plan,
                chosen=subscription,
                tenant=workspace,
            )

        record_audit(
            'subscription_create',
            request,
            tenant=workspace_tenant(request, request.user),
            resource_type='Subscription',
            resource_id=subscription.pk,
            details={
                'plan_id': plan.pk,
                'plan_name': plan.name,
                'product': plan.product,
            },
        )

        return Response(SubscriptionSerializer(subscription).data, status=status.HTTP_201_CREATED)

    def _record_dedup_decision(
        self, request, *, branch, plan, existing=None, pending=None, chosen=None,
        rejected_reason=None, previous_plan_name=None, tenant=None,
    ):
        """订阅查重闸的留痕。

        候选池是「当前工作空间里这个产品的既有订阅」—— 判定问的是
        「这一笔该落到哪条订阅上」，被排除的那些是实质内容。
        """
        from audit.judgement import candidate, record_decision, tradeoff

        candidates = []
        if existing is not None:
            candidates.append(candidate(
                existing.pk, f'已有活跃订阅（{existing.plan.name}）', selected=False,
                attributes={'subscription_id': existing.pk, 'status': existing.status},
            ))
        if pending is not None and (chosen is None or chosen.pk != pending.pk):
            candidates.append(candidate(
                pending.pk, f'已有待支付订阅（{pending.plan.name}）', selected=False,
                attributes={'subscription_id': pending.pk, 'status': pending.status},
            ))
        if chosen is not None:
            candidates.append(candidate(
                chosen.pk, f'本次使用的订阅（{chosen.plan.name}）', selected=True,
                attributes={'subscription_id': chosen.pk, 'status': chosen.status},
            ))

        tradeoffs = []
        if branch == 'REJECT_ACTIVE_EXISTS':
            tradeoffs.append(tradeoff(
                dimension='subscription_count',
                preferred='不新增订阅',
                rejected=[f'为 {plan.get_product_display()} 再开一笔'],
                rationale='同一工作空间同一产品只保留一笔活跃订阅',
            ))
        elif branch == 'REJECT_LIVE_ORDER':
            tradeoffs.append(tradeoff(
                dimension='plan_change',
                preferred=f'保持原套餐 {pending.plan.name} 直到订单完成',
                rejected=[f'切换到 {plan.name}'],
                rationale='在飞订单的金额按原套餐算，订单未完成时改套餐会让钱和货对不上',
            ))
        elif branch == 'REUSE_SAME_PLAN':
            tradeoffs.append(tradeoff(
                dimension='subscription_count',
                preferred='复用已有的待支付订阅',
                rejected=['新建一笔待支付订阅'],
                rationale='同一产品只留一笔待支付订阅；连点两次会开出两笔都能付的订单',
            ))
        elif branch == 'SWITCH_PLAN':
            tradeoffs.append(tradeoff(
                dimension='plan_change',
                preferred=f'切换到 {plan.name}',
                rejected=[f'保留 {previous_plan_name}'],
                rationale='原套餐尚未生成支付订单，改套餐不会造成金额错位',
            ))
        elif branch == 'CREATE_NEW':
            tradeoffs.append(tradeoff(
                dimension='subscription_count',
                preferred='新建一笔待支付订阅',
                rejected=['复用其它产品的订阅'],
                rationale='当前工作空间该产品没有任何待支付订阅',
            ))

        record_decision(
            point='subscription_dedup_gate',
            branch=branch,
            subject_type='subscription_plan',
            subject_id=plan.pk,
            tenant=tenant,
            action_ref=f'plan:{plan.pk}',
            action_type='subscription.create',
            summary=(
                f'{plan.get_product_display()} 的订阅判定：{branch}'
            ),
            rejected_reason=rejected_reason,
            candidates=candidates,
            tradeoffs=tradeoffs,
            constraints=[
                f'查重范围：当前工作空间 + 产品 {plan.product}',
                f'目标套餐 {plan.name}',
            ],
            principal_user=request.user,
        )

    @action(detail=True, methods=['post'])
    def activate(self, request, pk=None):
        """
        开通订阅并创建租户: POST /api/subscriptions/{id}/activate/
        Body: { "company_email": "user@company.com", "tenant_name": "我的公司" }
        """
        # 检查归属：只能操作**自己的、且在当前工作空间里**的订阅
        # （还没绑工作空间的那笔也算 —— 那正是「付了钱还没确认开通」的那笔）。
        # 只校验 user 归属是不够的：人在 B 公司时，能对 A 公司的订阅点开通。
        claim = workspace_claim(request)
        subscription = self._workspace_queryset().filter(pk=pk).first()
        if subscription is None:
            self._record_binding_decision(
                request, pk=pk, branch='REJECT_SUBSCRIPTION_NOT_ACCESSIBLE',
                rejected_reason='订阅不存在或不属于当前工作空间', claim=claim,
            )
            return Response(
                {'error': '订阅不存在或无权操作'},
                status=status.HTTP_404_NOT_FOUND
            )

        # 检查状态：支付成功时 PaymentTransaction.mark_paid() 会把订阅直接置为
        # active（那是「钱已收」的事实），租户是这一步才建的。
        # 所以这里不能只认 pending —— 只认 pending 的话，用户付完钱点「确认开通」
        # 会被 400 挡回去，永远开不出租户。
        if subscription.status not in ('pending', 'active'):
            self._record_binding_decision(
                request, pk=pk, branch='REJECT_STATUS_NOT_OPENABLE',
                rejected_reason='订阅状态不是待开通', claim=claim,
                subject=subscription,
            )
            return Response(
                {'error': '订阅状态不是待开通'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 检查是否有已支付的 PaymentTransaction
        has_paid = subscription.payment_transactions.filter(status='paid').exists()
        if not has_paid:
            self._record_binding_decision(
                request, pk=pk, branch='REJECT_NOT_PAID',
                rejected_reason='该订阅尚未支付', claim=claim,
                subject=subscription,
            )
            return Response(
                {'error': '该订阅尚未支付，无法开通'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 已经挂到租户上了 —— 重复调用返回同一个租户，不能再建一个。
        if subscription.tenant_id:
            tenant = subscription.tenant
            self._record_binding_decision(
                request, pk=pk, branch='ALREADY_BOUND',
                subject=subscription, tenant=tenant, claim=claim,
            )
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
            self._record_binding_decision(
                request, pk=pk, branch='REJECT_MISSING_TENANT_FIELDS',
                rejected_reason='company_email 和 tenant_name 是必填项', claim=claim,
                subject=subscription,
            )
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
        pool = list(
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
        #
        # 判定统一走 fipai/tenancy.py（跟订阅列表、查重、权限计算同一套），
        # 这里原来自己读了一遍 JWT 的 tenant_id claim。
        existing_membership = current_workspace_membership(request, request.user)
        if existing_membership is None:
            # 当前工作空间定不下来（令牌里没有租户、或者租户已失效）：
            # 退回最早的那个在职可用工作空间 —— 他确实是成员，
            # 总得把这笔订阅挂到某个他名下的公司上，
            # 而不是凭空给他建一个新公司。
            existing_membership = pool[0] if pool else None
            branch = (
                'BOUND_BY_EARLIEST_MEMBERSHIP_AFTER_INVALID_CLAIM'
                if claim is not None else 'BOUND_BY_EARLIEST_MEMBERSHIP'
            )
        else:
            branch = (
                'BOUND_BY_WORKSPACE_CLAIM'
                if claim is not None else 'BOUND_BY_EARLIEST_MEMBERSHIP'
            )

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
            self._record_binding_decision(
                request, pk=pk, branch=branch, subject=subscription,
                tenant=existing_membership.tenant, pool=pool,
                claim=claim, chosen=existing_membership,
            )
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

        self._record_binding_decision(
            request, pk=pk, branch='CREATED_NEW_TENANT', subject=subscription,
            tenant=tenant, pool=pool, claim=claim,
        )

        return Response({
            'tenant_id': tenant.id,
            'tenant_name': tenant.name,
            'subscription_id': subscription.id,
            'status': 'active',
        })

    def _record_binding_decision(
        self, request, *, pk, branch, subject=None, tenant=None, pool=None,
        rejected_reason=None, claim=None, chosen=None,
    ):
        """订阅绑定判定的留痕。

        候选池是这个人名下的在职可用工作空间 —— 判定问的是
        「这笔已付款的订阅该落到哪家公司」。一个都没有时，
        判定的结论是新建一家公司（这时候选池为 0，新建的那家是被选中的）。
        """
        from audit.judgement import candidate, record_decision, tradeoff

        pool = pool or []
        candidates = [
            candidate(
                m.pk, m.tenant.name,
                selected=(chosen is not None and m.pk == chosen.pk),
                attributes={'tenant_id': m.tenant_id, 'role': m.role, 'member_id': m.pk},
            )
            for m in pool
        ]
        if branch == 'CREATED_NEW_TENANT' and tenant is not None:
            candidates.append(candidate(
                tenant.pk, f'新建工作空间「{tenant.name}」', selected=True,
                attributes={'tenant_id': tenant.pk, 'role': 'owner', 'new': True},
            ))

        tradeoffs = []
        if branch in ('BOUND_BY_WORKSPACE_CLAIM', 'BOUND_BY_EARLIEST_MEMBERSHIP_AFTER_INVALID_CLAIM'):
            tradeoffs.append(tradeoff(
                dimension='binding_target',
                preferred='按当前请求所在的工作空间绑定',
                rejected=[m.tenant.name for m in pool if chosen is None or m.pk != chosen.pk],
                rationale='产品权限按订阅所在租户算；绑错公司等于用户付了钱却进不去',
            ))
        elif branch == 'BOUND_BY_EARLIEST_MEMBERSHIP':
            tradeoffs.append(tradeoff(
                dimension='binding_target',
                preferred='按成员关系 id 最小（加入最早）绑定',
                rejected=[m.tenant.name for m in pool if chosen is None or m.pk != chosen.pk],
                rationale='令牌里没有租户上下文时，按加入顺序定落点，不让数据库返回顺序决定',
            ))
        elif branch == 'CREATED_NEW_TENANT':
            tradeoffs.append(tradeoff(
                dimension='binding_target',
                preferred='新建一个工作空间',
                rejected=[],
                rationale='这个人名下没有任何在职可用工作空间，没有落点只能新建',
            ))

        record_decision(
            point='subscription_activation_binding',
            branch=branch,
            subject_type='subscription',
            subject_id=subject.pk if subject is not None else pk,
            tenant=tenant,
            action_ref=f'subscription:{pk}',
            action_type='subscription.activate',
            summary=(
                f'订阅 {pk} 的绑定判定：{branch}'
                + (f'，落到「{tenant.name}」' if tenant is not None else '')
            ),
            rejected_reason=rejected_reason,
            candidates=candidates,
            tradeoffs=tradeoffs,
            constraints=[
                f'令牌声明的 tenant_id：{claim if claim is not None else "（无）"}',
                '候选池：该用户在职且租户可用的成员关系，按成员关系 id 排序',
            ],
            principal_user=request.user,
        )

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """取消订阅"""
        # 必须落在**当前工作空间**里。人在 B 公司时能取消 A 公司的订阅 ——
        # 取消后 A 公司全员的该产品权限立刻缩水（产品权限是按
        # 「该租户的活跃订阅」算的），这是可用性破坏，不是数据泄露。
        subscription = self._workspace_queryset().filter(pk=pk).first()
        if subscription is None:
            return Response(
                {'error': '订阅不存在或不属于当前工作空间'},
                status=status.HTTP_404_NOT_FOUND,
            )
        if subscription.status != 'active':
            return Response({'error': '订阅未生效，无法取消'}, status=status.HTTP_400_BAD_REQUEST)

        subscription.cancel()
        record_audit(
            'subscription_cancel',
            request,
            tenant=subscription.tenant or workspace_tenant(request, request.user),
            resource_type='Subscription',
            resource_id=subscription.pk,
            details={'plan_name': subscription.plan.name},
        )
        return Response({'message': '订阅已取消'})

    @action(detail=False, methods=['get'])
    def active(self, request):
        """获取**当前工作空间**的活跃订阅"""
        subscriptions = self._workspace_queryset().filter(
            status='active',
            end_date__gt=timezone.now()
        )
        return Response(SubscriptionSerializer(subscriptions, many=True).data)
