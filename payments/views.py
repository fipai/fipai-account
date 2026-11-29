"""
Payments API Views
"""
import uuid
import logging
from decimal import Decimal
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny

from .models import PaymentConflictError, PaymentTransaction, RefundRequest
from .gateways import get_gateway, get_available_gateways
from .serializers import PaymentTransactionSerializer, RefundRequestSerializer, RefundRequestCreateSerializer
from audit.utils import record as record_audit
from fipai.mixins import WriteProtectedViewSet
from fipai.tenancy import scope_to_workspace, workspace_q, workspace_tenant
from subscriptions.models import Subscription
from subscriptions.serializers import SubscriptionSerializer

logger = logging.getLogger(__name__)


class PaymentViewSet(WriteProtectedViewSet, viewsets.ModelViewSet):
    """支付管理。订单金额、支付状态由网关回调写入，用户端不提供改写入口。"""
    queryset = PaymentTransaction.objects.all()
    serializer_class = PaymentTransactionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        """支付记录按**当前工作空间**收窄。

        以前只按 user 过滤 —— 一个人在 A、B 两家公司各付过款，
        两边的订单金额、交易号混在一个列表里。交易号是支付网关侧的凭据，
        跟订单号配对就能去网关侧查这笔单，属于不该跨公司看到的东西。

        收窄口径与 /api/auth/orders/ 一致（都走 scope_to_workspace）：
        当前工作空间的算，绑到别的工作空间的不算，
        还没绑工作空间的那笔（付了钱没点确认开通）算当前工作空间的。
        """
        return scope_to_workspace(
            PaymentTransaction.objects.filter(user=self.request.user),
            self.request,
            user=self.request.user,
            related_prefix='subscription__',
        )

    @action(detail=False, methods=['post'])
    def create_order(self, request):
        """创建支付订单。同一笔订阅只保留一笔在途订单。"""
        subscription_id = request.data.get('subscription_id')
        gateway_name = request.data.get('gateway', 'alipay')

        if not subscription_id:
            return Response({'error': 'subscription_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        base_url = getattr(settings, 'BASE_URL', 'https://account.fipai.cn')
        notify_url = f"{base_url}/api/payments/callback/{gateway_name}/"

        # 锁住订阅行直到订单建好：并发下单要串行，否则两次请求各开一笔订单，
        # 用户手上就有两张能付的二维码 —— 付两次钱。
        with transaction.atomic():
            # 订阅必须落在**当前工作空间**里（或还没绑工作空间）。
            # 只校验 user 归属是不够的：人在 B 公司时，可以对 A 公司的订阅
            # 下单 —— 于是 A 公司账上多出一笔用户没在那个工作空间下确认的订单，
            # 金额按 A 的套餐算，付款二维码也真的发得出去。
            subscription = (
                Subscription.objects.select_for_update()
                .filter(id=subscription_id, user=request.user)
                .filter(workspace_q(request, request.user))
                .first()
            )
            if subscription is None:
                return Response(
                    {'error': '订阅不存在或不属于当前工作空间'},
                    status=status.HTTP_404_NOT_FOUND,
                )

            if subscription.status != 'pending':
                return Response({'error': '订阅状态不是待支付'}, status=status.HTTP_400_BAD_REQUEST)

            # 同一笔订阅上还没付掉的订单：直接复用，把同一张二维码再给用户一次。
            live_orders = list(
                PaymentTransaction.objects.filter(
                    subscription=subscription,
                    gateway=gateway_name,
                    status='pending',
                ).order_by('-created_at')
            )
            live_order = live_orders[0] if live_orders else None

            if live_order is not None and live_order.pay_url:
                self._record_order_reuse(
                    request, 'REUSE_LIVE_ORDER', subscription, live_orders,
                    chosen=live_order, gateway_name=gateway_name,
                )
                return Response({
                    'code': 0,
                    'message': 'success',
                    'data': {
                        'payment_id': live_order.id,
                        'out_trade_no': live_order.out_trade_no,
                        'trade_no': None,
                        'pay_url': live_order.pay_url,
                        'qr_code': live_order.qr_code or None,
                        'amount': str(live_order.amount),
                        'subject': live_order.subject,
                    }
                })

            # 计算金额
            amount = subscription.plan.price
            if subscription.plan.period == 'yearly':
                amount = subscription.plan.yearly_price

            self._record_amount_selection(
                request, subscription, amount,
                branch='YEARLY_PRICE' if subscription.plan.period == 'yearly' else 'MONTHLY_PRICE',
            )

            # 生成订单号 - 格式: FIP{gateway}{timestamp}{random}
            # 支付宝/微信订单号长度限制内，确保唯一性
            # 这里必须用 gateway_name：gateway 这个名字在下面才被赋值，
            # 提前读会直接 UnboundLocalError（这个端点以前从没跑通过）。
            out_trade_no = f"FIP{gateway_name.upper()}{timezone.now().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:6].upper()}"

            if live_order is not None:
                # 上一次下单没拿到支付链接（网关调用失败），那笔留着只会让用户
                # 拿到两个互相打架的订单号 —— 关掉，重开一笔。
                live_order.status = 'closed'
                live_order.save(update_fields=['status', 'updated_at'])

            # 创建支付订单
            payment = PaymentTransaction.objects.create(
                user=request.user,
                subscription=subscription,
                gateway=gateway_name,
                amount=amount,
                out_trade_no=out_trade_no,
                subject=f"{subscription.plan.get_product_display()} {subscription.plan.get_tier_display()}",
            )

            self._record_order_reuse(
                request,
                'CLOSE_AND_REOPEN' if live_order is not None else 'CREATE_NEW',
                subscription, live_orders,
                chosen=payment, gateway_name=gateway_name,
            )

            # 调用支付网关
            try:
                gateway = get_gateway(gateway_name)
                result = gateway.create_order(
                    out_trade_no=out_trade_no,
                    amount=amount,
                    subject=payment.subject,
                    notify_url=notify_url,
                    return_url=f"{base_url}/subscriptions"
                )

                if result['code'] == 0:
                    # 支付链接要存下来：下次再点「去支付」时复用同一张二维码，
                    # 而不是再开一笔订单让用户付两次。
                    payment.pay_url = result['data'].get('pay_url') or ''
                    payment.qr_code = (
                        result['data'].get('qr_code') or result['data'].get('code_url') or ''
                    )
                    payment.save(update_fields=['pay_url', 'qr_code', 'updated_at'])
                    return Response({
                        'code': 0,
                        'message': 'success',
                        'data': {
                            'payment_id': payment.id,
                            'out_trade_no': out_trade_no,
                            'trade_no': result['data'].get('trade_no'),
                            'pay_url': payment.pay_url or None,
                            'qr_code': payment.qr_code or None,
                            'amount': str(amount),
                            'subject': payment.subject,
                        }
                    })

                # 网关返回失败：细节只进日志，不回给终端用户。
                logger.warning(
                    'payment_order_rejected',
                    extra={'gateway': gateway_name, 'error_code': 'gateway_create_failed'},
                )
                payment.status = 'closed'
                payment.save(update_fields=['status', 'updated_at'])
                return Response(
                    {'error': '支付通道暂时不可用，请稍后重试'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            except Exception as e:
                # 异常原文可能带着网关密钥前缀、主机名、内网地址，不能原样回给终端用户。
                logger.exception('Create payment order failed: %s', e)
                payment.status = 'closed'
                payment.save(update_fields=['status', 'updated_at'])
                return Response(
                    {'error': '支付通道暂时不可用，请稍后重试'},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

    def _record_amount_selection(self, request, subscription, amount, *, branch):
        """金额取值判定 —— 月付价与年付价二选一。

        套餐的 ``price`` 是月价、``yearly_price`` 是年价（年付 8.3 折，
        见 subscriptions/models.py）。选哪一个由套餐的 period 字段拍定，
        不是「哪个大取哪个」—— 这是一次被规则定死的选择，所以要留痕。
        """
        from audit.judgement import candidate, record_decision, tradeoff

        plan = subscription.plan
        monthly = plan.price
        yearly = plan.yearly_price
        is_yearly = branch == 'YEARLY_PRICE'

        record_decision(
            point='billing_amount_selection',
            branch=branch,
            subject_type='subscription',
            subject_id=subscription.pk,
            tenant=subscription.tenant,
            action_ref=f'subscription:{subscription.pk}',
            action_type='payment.amount_select',
            summary=(
                f'订阅 {subscription.pk} 的金额取值：{branch}，本次金额 {amount}'
            ),
            candidates=[
                candidate(
                    'plan_price', f'月付价 {monthly}',
                    selected=(not is_yearly),
                    attributes={'value': str(monthly), 'period': 'monthly'},
                ),
                candidate(
                    'plan_yearly_price', f'年付价 {yearly}',
                    selected=is_yearly,
                    attributes={'value': str(yearly), 'period': 'yearly'},
                ),
            ],
            tradeoffs=[tradeoff(
                dimension='billing_period',
                preferred=f'按套餐周期 {plan.period} 取价',
                rejected=[f'年付价 {yearly}' if is_yearly else f'月付价 {monthly}'],
                rationale='套餐的 period 字段写明这一档是月付还是年付，取错价就是收错钱',
            )],
            constraints=[
                f'套餐 {plan.name}（period={plan.period}）',
                f'本次下单金额 {amount}',
            ],
            principal_user=request.user,
        )

    def _record_order_reuse(self, request, branch, subscription, pool, *,
                            chosen=None, gateway_name=''):
        """在途订单复用判定。

        候选池是这笔订阅在这个网关下的待支付订单 —— 判定问的是
        「这次点『去支付』用哪一张二维码」。同一笔订阅只能有一张能付的码：
        两张都能付，用户就可能付两次钱。
        """
        from audit.judgement import candidate, record_decision, tradeoff

        candidates = [
            candidate(
                order.pk, f'待支付订单 {order.out_trade_no}',
                selected=(chosen is not None and order.pk == chosen.pk),
                attributes={
                    'payment_id': order.pk,
                    'out_trade_no': order.out_trade_no,
                    'gateway': order.gateway,
                    'pay_url_ready': bool(order.pay_url),
                    'status': order.status,
                },
            )
            for order in pool
        ]

        tradeoffs = []
        if branch == 'REUSE_LIVE_ORDER':
            tradeoffs.append(tradeoff(
                dimension='order_count',
                preferred='复用同一笔在途订单的支付链接',
                rejected=['再开一笔新订单'],
                rationale='同一笔订阅只保留一笔在途订单；两张码都能付会让人付两次钱',
            ))
        elif branch == 'CLOSE_AND_REOPEN':
            tradeoffs.append(tradeoff(
                dimension='order_count',
                preferred='关掉没有支付链接的旧订单，另开一笔',
                rejected=['继续挂着那笔拿不到支付链接的订单'],
                rationale='旧订单没有支付链接，留着只会让用户拿到两个互相打架的订单号',
            ))
        elif branch == 'CREATE_NEW':
            tradeoffs.append(tradeoff(
                dimension='order_count',
                preferred='新建一笔订单',
                rejected=['复用其它订单'],
                rationale='这笔订阅在这个网关下没有任何待支付订单',
            ))

        constraints = [
            f'候选池：订阅 {subscription.pk} 在网关 {gateway_name} 下的待支付订单',
            '判定时点：订单尚未送网关',
        ]
        if branch == 'CLOSE_AND_REOPEN':
            constraints.append('上一笔订单没有支付链接（网关调用未返回 pay_url）')

        record_decision(
            point='payment_order_reuse',
            branch=branch,
            subject_type='subscription',
            subject_id=subscription.pk,
            tenant=subscription.tenant,
            action_ref=f'subscription:{subscription.pk}',
            action_type='payment.order_create',
            summary=f'订阅 {subscription.pk} 的下单判定：{branch}',
            candidates=candidates,
            tradeoffs=tradeoffs,
            constraints=constraints,
            principal_user=request.user,
        )

    @action(detail=False, methods=['get'])
    def query(self, request):
        """锁定本地订单，并仅以本地订单号查询和核验网关状态。"""
        requested_out_trade_no = request.query_params.get('out_trade_no')
        payment_id = request.query_params.get('payment_id')

        if not requested_out_trade_no and not payment_id:
            return Response(
                {'error': 'out_trade_no or payment_id is required'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                locked_payments = PaymentTransaction.objects.select_for_update().filter(
                    user=request.user
                )
                if payment_id:
                    payment = locked_payments.get(id=payment_id)
                else:
                    payment = locked_payments.get(
                        out_trade_no=requested_out_trade_no
                    )

                if (
                    payment_id
                    and requested_out_trade_no
                    and requested_out_trade_no != payment.out_trade_no
                ):
                    return Response(
                        {'error': 'payment identifiers do not match'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                if payment.status != 'pending':
                    return Response({
                        'code': 0,
                        'data': {
                            'status': payment.status,
                            'paid_at': payment.paid_at,
                        },
                    })

                gateway = get_gateway(payment.gateway)
                result = gateway.query_order(payment.out_trade_no)
                if not isinstance(result, dict) or result.get('code') != 0:
                    logger.warning(
                        'payment_query_rejected',
                        extra={
                            'gateway': payment.gateway,
                            'error_code': 'gateway_query_failed',
                        },
                    )
                    return Response(
                        {'error': '支付状态验证失败'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                query_data = result.get('data')
                if not isinstance(query_data, dict):
                    return Response(
                        {'error': '支付状态验证失败'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                if query_data.get('status') == 'paid':
                    queried_trade_no = query_data.get('trade_no')
                    try:
                        queried_amount = Decimal(query_data.get('amount'))
                    except (TypeError, ValueError, ArithmeticError):
                        queried_amount = None

                    paid_response_valid = all([
                        query_data.get('out_trade_no') == payment.out_trade_no,
                        queried_amount == payment.amount,
                        query_data.get('currency') == 'CNY',
                        isinstance(queried_trade_no, str),
                        bool(queried_trade_no.strip()) if isinstance(queried_trade_no, str) else False,
                    ])
                    if not paid_response_valid:
                        return Response(
                            {'error': '支付状态验证失败'},
                            status=status.HTTP_400_BAD_REQUEST,
                        )

                    payment.mark_paid(queried_trade_no.strip())

                return Response({
                    'code': 0,
                    'data': {
                        'status': payment.status,
                        'paid_at': payment.paid_at,
                    },
                })

        except PaymentTransaction.DoesNotExist:
            return Response(
                {'error': '订单不存在'},
                status=status.HTTP_404_NOT_FOUND,
            )
        except PaymentConflictError:
            return Response(
                {'error': '支付状态验证失败'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception:
            logger.warning(
                'payment_query_rejected',
                extra={'gateway': 'unknown', 'error_code': 'processing_exception'},
            )
            return Response(
                {'error': '支付状态验证失败'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=False, methods=['get'])
    def available_gateways(self, request):
        """获取可用的支付渠道"""
        gateways = get_available_gateways()
        return Response({'code': 0, 'data': gateways})


class RefundRequestViewSet(WriteProtectedViewSet, viewsets.ModelViewSet):
    """退款申请管理"""
    queryset = RefundRequest.objects.all()
    permission_classes = [IsAuthenticated]
    serializer_class = RefundRequestSerializer

    def get_queryset(self):
        """退款申请按**当前工作空间**收窄。

        退款单上有金额、交易号，还有运营审批的备注（process_note）。
        以前只按 user 过滤 —— 人在 B 公司时，A 公司的退款单（连同运营批注）
        会一起列出来。和 /api/payments/ 是同一类问题，同一个口径。
        """
        return scope_to_workspace(
            RefundRequest.objects.filter(user=self.request.user),
            self.request,
            user=self.request.user,
            related_prefix='subscription__',
        )

    def create(self, request, *args, **kwargs):
        """用户提交退款申请"""
        serializer = RefundRequestCreateSerializer(data=request.data, context={'request': request})
        if not serializer.is_valid():
            return Response({'error': serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        transaction_id = serializer.validated_data['transaction_id']
        reason = serializer.validated_data['reason']

        transaction = PaymentTransaction.objects.filter(
            id=transaction_id, user=request.user,
        ).first()
        if transaction is None:
            return Response(
                {'error': '支付交易不存在或不属于当前工作空间'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # 创建退款申请
        refund = RefundRequest.objects.create(
            user=request.user,
            transaction=transaction,
            subscription=transaction.subscription,
            amount=transaction.amount,
            reason=reason,
            status='pending'
        )

        record_audit(
            'refund_request',
            request,
            user=request.user,
            tenant=transaction.subscription.tenant or workspace_tenant(request, request.user),
            resource_type='RefundRequest',
            resource_id=refund.pk,
            details={
                'transaction_id': transaction.pk,
                'amount': str(transaction.amount),
                'reason': reason,
            },
        )

        return Response(
            RefundRequestSerializer(refund).data,
            status=status.HTTP_201_CREATED
        )

    @action(detail=True, methods=['get'])
    def status(self, request, pk=None):
        """查询退款状态"""
        refund = self.get_object()
        return Response({
            'id': refund.id,
            'status': refund.status,
            'status_display': refund.get_status_display(),
            'amount': str(refund.amount),
            'reason': refund.reason,
            'processed_at': refund.processed_at,
            'process_note': refund.process_note,
            'created_at': refund.created_at,
        })


class PaymentCallbackView(APIView):
    """支付网关服务端回调。"""
    permission_classes = [AllowAny]

    @staticmethod
    def _response(gateway_name, success):
        """返回网关可识别且不泄露内部错误的稳定响应。"""
        if gateway_name == 'alipay':
            return HttpResponse(
                'success' if success else 'failure',
                status=200 if success else 400,
                content_type='text/plain',
            )
        if gateway_name == 'wechat':
            return Response(
                {
                    'code': 'SUCCESS' if success else 'FAIL',
                    'message': '成功' if success else '回调处理失败',
                },
                status=status.HTTP_200_OK if success else status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {'code': 'FAIL', 'message': '回调处理失败'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    @staticmethod
    def _reject(gateway_name, error_code):
        """回调边界只记录固定事件、网关和内部错误码。"""
        logger.warning(
            'payment_callback_rejected',
            extra={'gateway': gateway_name, 'error_code': error_code},
        )

    @staticmethod
    def _trade_no(data):
        return data.get('trade_no') or data.get('transaction_id') or ''

    @staticmethod
    def _safe_callback_data(gateway_name, data, trade_status, amount):
        """仅持久化状态核对所需字段，不保存完整回调或签名。"""
        return {
            'gateway': gateway_name,
            'trade_no': PaymentCallbackView._trade_no(data),
            'trade_status': trade_status,
            'amount': str(amount),
        }

    @staticmethod
    def _record_trust_gate(branch, *, gateway_name, out_trade_no=None, payment=None,
                            rejected_reason=None, constraints=None, trade_no=None,
                            amount=None, trade_status=None):
        """支付回调信任闸的留痕。

        这一闸是**逐条核对**（验签、订单号、网关、金额、交易号），
        不是在若干候选里挑一个 —— 所以 candidates 显式空数组，
        候选池为 0 就是 0，不硬凑。

        操作者是支付网关，不是登录用户（回调端点是匿名入口）。
        """
        from audit.judgement import record_decision

        subscription = getattr(payment, 'subscription', None)
        subject_id = payment.pk if payment is not None else (out_trade_no or 'unknown')

        base_constraints = [
            f'网关 {gateway_name}',
            f'商户订单号 {out_trade_no if out_trade_no else "（无）"}',
            f'回调金额 {amount if amount is not None else "（无）"}',
            f'回调状态 {trade_status if trade_status else "（无）"}',
        ]
        if trade_no:
            base_constraints.append(f'渠道交易号 {trade_no}')
        if constraints:
            base_constraints.extend(constraints)

        record_decision(
            point='payment_callback_trust_gate',
            branch=branch,
            subject_type='payment_transaction',
            subject_id=subject_id,
            tenant=getattr(subscription, 'tenant', None),
            action_ref=f'payment:{payment.pk}' if payment is not None else None,
            action_type='payment.callback',
            summary=(
                f'支付回调信任闸：{branch}'
                + (f'（订单 {out_trade_no}）' if out_trade_no else '')
            ),
            rejected_reason=rejected_reason,
            candidates=[],
            tradeoffs=[],
            constraints=base_constraints,
            principal_type='service',
            principal_id='account.payment_callback',
        )

    def post(self, request, gateway_name):
        """一次验签/解密后，在行锁事务内执行订单状态转换。"""
        out_trade_no = None
        trade_status = None
        amount = None
        try:
            # 微信 SDK 必须接收未经 DRF 重编码的原始请求体。
            raw_body = request.body
            gateway = get_gateway(gateway_name)
            trusted_data = gateway.parse_callback(
                data=request.data,
                headers=request.headers,
                raw_body=raw_body,
            )
            if trusted_data is None:
                self._reject(gateway_name, 'untrusted_callback')
                self._record_trust_gate(
                    'REJECT_UNTRUSTED_CALLBACK',
                    gateway_name=gateway_name,
                    rejected_reason='网关验签/解密未通过',
                )
                return self._response(gateway_name, False)

            out_trade_no, trade_status, amount = gateway.get_trade_status(trusted_data)
            if not out_trade_no:
                self._reject(gateway_name, 'missing_order_number')
                self._record_trust_gate(
                    'REJECT_MISSING_ORDER_NUMBER',
                    gateway_name=gateway_name,
                    rejected_reason='回调没有带出商户订单号',
                )
                return self._response(gateway_name, False)

            amount = Decimal(amount)
            with transaction.atomic():
                payment = (
                    PaymentTransaction.objects.select_for_update()
                    .get(out_trade_no=out_trade_no)
                )
                if payment.gateway != gateway_name:
                    self._reject(gateway_name, 'gateway_mismatch')
                    self._record_trust_gate(
                        'REJECT_GATEWAY_MISMATCH',
                        gateway_name=gateway_name,
                        out_trade_no=out_trade_no,
                        payment=payment,
                        amount=amount,
                        trade_status=trade_status,
                        rejected_reason='回调网关与订单记录的网关不一致',
                        constraints=[f'订单记录的网关 {payment.gateway}'],
                    )
                    return self._response(gateway_name, False)
                if amount != payment.amount:
                    self._reject(gateway_name, 'amount_mismatch')
                    self._record_trust_gate(
                        'REJECT_AMOUNT_MISMATCH',
                        gateway_name=gateway_name,
                        out_trade_no=out_trade_no,
                        payment=payment,
                        amount=amount,
                        trade_status=trade_status,
                        rejected_reason='回调金额与订单金额不一致',
                        constraints=[f'订单金额 {payment.amount}'],
                    )
                    return self._response(gateway_name, False)

                if trade_status == 'paid':
                    incoming_trade_no = self._trade_no(trusted_data)
                    if not isinstance(incoming_trade_no, str) or not incoming_trade_no.strip():
                        self._reject(gateway_name, 'missing_transaction_number')
                        self._record_trust_gate(
                            'REJECT_MISSING_TRANSACTION_NUMBER',
                            gateway_name=gateway_name,
                            out_trade_no=out_trade_no,
                            payment=payment,
                            amount=amount,
                            trade_status=trade_status,
                            rejected_reason='回调没有带出非空的渠道交易号',
                        )
                        return self._response(gateway_name, False)
                    incoming_trade_no = incoming_trade_no.strip()

                    if (
                        payment.status == 'paid'
                        and payment.trade_no
                        and payment.trade_no != incoming_trade_no
                    ):
                        self._reject(gateway_name, 'transaction_mismatch')
                        self._record_trust_gate(
                            'REJECT_TRANSACTION_MISMATCH',
                            gateway_name=gateway_name,
                            out_trade_no=out_trade_no,
                            payment=payment,
                            amount=amount,
                            trade_status=trade_status,
                            trade_no=incoming_trade_no,
                            rejected_reason='已支付订单的交易号不得变更',
                            constraints=[
                                f'订单现有交易号 {payment.trade_no}',
                                f'回调交易号 {incoming_trade_no}',
                            ],
                        )
                        return self._response(gateway_name, False)

                    trade_number_in_use = (
                        PaymentTransaction.objects.select_for_update()
                        .filter(
                            gateway=gateway_name,
                            trade_no=incoming_trade_no,
                        )
                        .exclude(pk=payment.pk)
                        .exists()
                    )
                    if trade_number_in_use:
                        self._reject(gateway_name, 'transaction_already_bound')
                        self._record_trust_gate(
                            'REJECT_TRANSACTION_ALREADY_BOUND',
                            gateway_name=gateway_name,
                            out_trade_no=out_trade_no,
                            payment=payment,
                            amount=amount,
                            trade_status=trade_status,
                            trade_no=incoming_trade_no,
                            rejected_reason='渠道交易号已被别的本地订单占用',
                        )
                        return self._response(gateway_name, False)

                    settled = payment.mark_paid(
                        trade_no=incoming_trade_no,
                        callback_data=self._safe_callback_data(
                            gateway_name, trusted_data, trade_status, amount
                        ),
                    )

                    self._record_trust_gate(
                        'ALLOW' if settled else 'ALREADY_SETTLED',
                        gateway_name=gateway_name,
                        out_trade_no=out_trade_no,
                        payment=payment,
                        amount=amount,
                        trade_status=trade_status,
                        trade_no=incoming_trade_no,
                        constraints=[
                            f'订单状态 {payment.status}',
                            '验签/网关/金额/交易号四项核对全部通过',
                        ],
                    )

                    record_audit(
                        'payment_callback',
                        request,
                        user=payment.user,
                        resource_type='PaymentTransaction',
                        resource_id=payment.pk,
                        details={
                            'gateway': gateway_name,
                            'out_trade_no': payment.out_trade_no,
                            'trade_no': incoming_trade_no,
                            'amount': str(amount),
                        },
                    )
                else:
                    # 回调可信但不是「已支付」（比如交易关闭）—— 不改状态，但仍是
                    # 一次被核对过的判定，不能不留痕。
                    self._record_trust_gate(
                        'ACCEPTED_NOT_PAID',
                        gateway_name=gateway_name,
                        out_trade_no=out_trade_no,
                        payment=payment,
                        amount=amount,
                        trade_status=trade_status,
                        constraints=[
                            f'订单状态 {payment.status}',
                            '验签/网关/金额三项核对通过，但回调状态不是已支付',
                        ],
                    )

            return self._response(gateway_name, True)

        except PaymentTransaction.DoesNotExist:
            self._reject(gateway_name, 'order_not_found')
            self._record_trust_gate(
                'REJECT_ORDER_NOT_FOUND',
                gateway_name=gateway_name,
                out_trade_no=out_trade_no,
                rejected_reason='本地没有这笔订单',
            )
            return self._response(gateway_name, False)
        except PaymentConflictError:
            self._reject(gateway_name, 'transaction_already_bound')
            self._record_trust_gate(
                'REJECT_TRANSACTION_ALREADY_BOUND',
                gateway_name=gateway_name,
                out_trade_no=out_trade_no,
                rejected_reason='渠道交易号已被别的本地订单占用',
            )
            return self._response(gateway_name, False)
        except Exception:
            self._reject(gateway_name, 'processing_exception')
            self._record_trust_gate(
                'REJECT_PROCESSING_EXCEPTION',
                gateway_name=gateway_name,
                out_trade_no=out_trade_no,
                amount=amount,
                trade_status=trade_status,
                rejected_reason='回调处理过程中发生异常',
            )
            return self._response(gateway_name, False)
