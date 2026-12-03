"""创建租户：租户 + 域名 + 管理员账号 + owner 成员关系。

**以前这条命令是完全跑不起来的**，三处硬伤叠在一起：

1. 模块级 ``from core.agents.models import Agent`` —— ``core`` 不是本仓的
   Django app（``INSTALLED_APPS`` 里没有），Django 加载管理命令时就会
   ImportError，命令连 ``--help`` 都打不出来；
2. ``from tenants.models import Tenant, Domain, User`` —— ``tenants.models``
   里没有 ``User``，Auth 用户模型得从 ``get_user_model()`` 取；
3. ``User.objects.create_user(..., tenant=tenant)`` —— 用户表上没有
   ``tenant`` 字段。人和租户的关系是 ``Tenant.owner``（外键）和
   ``TeamMember``（成员关系），不是用户表上的一个列。

现在：Agent 的创建按 ``tenants/api.py`` 的同一套做法处理 —— ``core`` 部署在
旁边时才建，没部署就明确告警并跳过（不能因为一个可选组件缺失就让整条命令
不可用）。
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from teams.models import TeamMember
from tenants.models import Domain, Tenant


class Command(BaseCommand):
    help = '创建新租户（租户 + 域名 + 管理员账号）；core 同部署时才附带默认 Agent'

    def add_arguments(self, parser):
        parser.add_argument('--name', type=str, required=True, help='租户公司名称')
        parser.add_argument('--slug', type=str, required=True, help='租户标识（用于子域名）')
        parser.add_argument('--domain', type=str, required=True, help='主域名（如 tenant1.example.com）')
        parser.add_argument('--email', type=str, help='管理员邮箱')
        parser.add_argument(
            '--password',
            type=str,
            required=True,
            help='管理员密码（必填；曾有默认值 admin123，已删除以防运维误用造成公开可猜账号）',
        )
        parser.add_argument('--phone', type=str, help='联系电话')

    def handle(self, *args, **options):
        name = options['name']
        slug = options['slug']
        domain = options['domain']
        email = options.get('email') or f'admin@{domain}'
        password = options['password']

        # 检查租户是否已存在
        if Tenant.objects.filter(slug=slug).exists():
            raise CommandError(f"租户 slug '{slug}' 已存在！")

        # 检查域名是否已存在
        if Domain.objects.filter(domain=domain).exists():
            raise CommandError(f"域名 '{domain}' 已被使用！")

        tenant = Tenant.objects.create(
            name=name,
            slug=slug,
            is_active=True,
        )
        self.stdout.write(self.style.SUCCESS(f'✅ 租户 "{name}" 创建成功'))

        Domain.objects.create(
            tenant=tenant,
            domain=domain,
            is_primary=True,
        )
        self.stdout.write(self.style.SUCCESS(f'✅ 域名 "{domain}" 绑定成功'))

        username = slug + '_admin'
        User = get_user_model()
        if User.objects.filter(username=username).exists():
            raise CommandError(f'管理员账号 "{username}" 已存在！')

        admin_user = User.objects.create_user(
            username=username,
            email=email,
            password=password,
            is_staff=True,
            is_superuser=True,
        )
        # 人与租户的关系挂在租户这一侧 —— 用户表上没有 tenant 列。
        tenant.owner = admin_user
        tenant.save(update_fields=['owner', 'updated_at'])
        TeamMember.objects.create(
            tenant=tenant,
            user=admin_user,
            role='owner',
            status='active',
        )
        self.stdout.write(self.style.SUCCESS(f'✅ 管理员用户 "{username}" 创建成功'))

        self._create_default_agents(tenant, slug)

        self.stdout.write('')
        self.stdout.write('=' * 50)
        self.stdout.write('🎉 租户创建完成！')
        self.stdout.write(f'   公司: {name}')
        self.stdout.write(f'   标识: {slug}')
        self.stdout.write(f'   域名: {domain}')
        self.stdout.write(f'   管理员: {username} / {password}')
        self.stdout.write('=' * 50)

    def _create_default_agents(self, tenant, slug: str):
        """默认 Agent 只在 ``core`` 与本服务同部署时才建。

        ``core`` 不是本仓的 Django app，模块级 import 会让整条命令
        ImportError（连 ``--help`` 都打不出来）。所以这里惰性导入：拿不到
        就明确告警并跳过，而不是让命令整个失败。
        """
        try:
            from core.agents.models import Agent  # type: ignore  # noqa: F401
        except ImportError:
            self.stdout.write(self.style.WARNING(
                '⚠️ 未找到 core.agents —— 跳过默认 Agent 创建（core 需与本服务同部署）。'
            ))
            return

        default_agents = [
            {
                'name': f'{slug}_planner',
                'agent_type': 'planner',
                'config': {'model': 'default', 'temperature': 0.7},
                'capabilities': ['planning', 'reasoning'],
                'is_active': True,
            },
            {
                'name': f'{slug}_worker',
                'agent_type': 'worker',
                'config': {'model': 'default', 'max_retries': 3},
                'capabilities': ['execution', 'tool_use'],
                'is_active': True,
            },
        ]

        for agent_data in default_agents:
            Agent.objects.create(tenant=tenant, **agent_data)
            self.stdout.write(self.style.SUCCESS(
                f'✅ Agent "{agent_data["name"]}" ({agent_data["agent_type"]}) 创建成功'
            ))
