"""把有效订阅的席位配额补齐到租户上。

开通流程里已经会自动同步（subscriptions.views.activate），但这套逻辑上线之前
就存在的租户不会自己变 —— 买了 100 席的公司，租户上还是模型默认的 5 席。
用这个命令补一次。

只升不降：取消订阅不会把人踢掉；席位回收靠人显式移除成员。
"""
from django.core.management.base import BaseCommand

from tenants.models import Tenant
from tenants.quota import planned_tenant_quota, sync_tenant_quota


class Command(BaseCommand):
    help = '把有效订阅的席位/配额同步到租户（只升不降）'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='只看会改什么，不落库',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        changed = []

        for tenant in Tenant.objects.filter(is_active=True).order_by('id').iterator():
            before = (tenant.max_users, tenant.max_api_calls)
            target = planned_tenant_quota(tenant)
            if target == before:
                continue
            changed.append((tenant.id, tenant.name, before, target))
            if not dry_run:
                sync_tenant_quota(tenant)

        for tenant_id, name, before, after in changed:
            self.stdout.write(
                f'租户 #{tenant_id} {name}: 席位 {before[0]} → {after[0]}, '
                f'月 API {before[1]} → {after[1]}'
            )

        verb = '将同步' if dry_run else '已同步'
        self.stdout.write(self.style.SUCCESS(f'{verb} {len(changed)} 个租户（共 {Tenant.objects.filter(is_active=True).count()} 个）'))
