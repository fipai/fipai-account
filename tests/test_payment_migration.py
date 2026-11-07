from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from payments.models import PaymentTransaction
from subscriptions.models import Subscription, SubscriptionPlan


class PaymentTradeNumberMigrationTest(TransactionTestCase):
    migrate_from = ('payments', '0002_refundrequest')
    migrate_to = ('payments', '0003_unique_gateway_trade_no')

    def setUp(self):
        super().setUp()
        MigrationExecutor(connection).migrate([self.migrate_from])

        self.user = get_user_model().objects.create_user(
            username='payment_migration_duplicate',
            password='testpass123',
        )
        self.plan = SubscriptionPlan.objects.create(
            product='datacognis',
            tier='professional',
            name='Payment migration plan',
            period='monthly',
            price=Decimal('10.00'),
        )
        self.subscription = Subscription.objects.create(
            user=self.user,
            plan=self.plan,
            status='pending',
        )

    def tearDown(self):
        # 表还停在 0002，ORM 的 delete() 会先 SELECT 全部字段（含新加的
        # pay_url / qr_code），列不存在就报错 —— 直接用 SQL 删。
        with connection.cursor() as cursor:
            cursor.execute('DELETE FROM payments_transaction')
        MigrationExecutor(connection).migrate([self.migrate_to])
        super().tearDown()

    def _insert_legacy_row(self, out_trade_no, trade_no):
        """按 0002 时的老结构直接写一行。

        表已经被迁移回 0002，pay_url / qr_code 两列还不存在，
        用现在的模型 insert 会报「no such column」。
        """
        from django.utils import timezone

        now = timezone.now()
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO payments_transaction
                    (user_id, subscription_id, gateway, amount, out_trade_no,
                     trade_no, status, subject, callback_data, callback_time,
                     created_at, updated_at, paid_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    self.user.pk,
                    self.subscription.pk,
                    'alipay',
                    Decimal('10.00'),
                    out_trade_no,
                    trade_no,
                    'paid',
                    'Duplicate migration fixture',
                    '{}',
                    None,
                    now,
                    now,
                    now,
                ],
            )

    def test_migration_rejects_existing_nonempty_gateway_trade_duplicates(self):
        self._insert_legacy_row('MIGRATION-DUPLICATE-ONE', 'EXISTING-DUPLICATE-TRADE')
        self._insert_legacy_row('MIGRATION-DUPLICATE-TWO', 'EXISTING-DUPLICATE-TRADE')

        with self.assertRaises(RuntimeError) as raised:
            MigrationExecutor(connection).migrate([self.migrate_to])

        message = str(raised.exception)
        self.assertIn('existing non-empty duplicates must be resolved first', message)
        self.assertIn('alipay:EXISTING-DUPLICATE-TRADE (2 rows)', message)
