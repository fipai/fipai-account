"""``create_tenant`` 管理命令必须真的能跑。

**以前这条命令是死的**：模块级 ``from core.agents.models import Agent`` ——
``core`` 不是本仓的 Django app，Django 加载管理命令时直接 ImportError，
连 ``--help`` 都打不出来；再加上 ``tenants.models`` 里根本没有 ``User``、
用户表上也没有 ``tenant`` 字段，这条命令从来没有被执行过一次。

锁住的契约：

1. 命令能跑完，租户 + 域名 + 管理员账号都落库；
2. 人与租户的关系挂在 ``Tenant.owner`` 和 ``TeamMember`` 上（owner 角色）——
   不是用户表上的一个列；
3. 重复 slug / 重复域名要报错，不能静默建出两个；
4. ``core`` 没部署时**不能**让命令整个失败 —— 默认 Agent 是可选的，跳过即可。
"""
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from teams.models import TeamMember
from tenants.models import Domain, Tenant

User = get_user_model()

PASSWORD = 'Tenant-Admin-Pw-2026'


class CreateTenantCommandTests(TestCase):
    def _create(self, **overrides):
        options = {
            'name': '示例科技有限公司',
            'slug': 'example-co',
            'domain': 'example.fipai.cn',
            'email': 'admin@example.fipai.cn',
            'password': PASSWORD,
        }
        options.update(overrides)
        stdout = StringIO()
        call_command(
            'create_tenant',
            '--name', options['name'],
            '--slug', options['slug'],
            '--domain', options['domain'],
            '--email', options['email'],
            '--password', options['password'],
            stdout=stdout,
        )
        return stdout.getvalue()

    def test_creates_tenant_domain_and_admin_user(self):
        self._create()

        tenant = Tenant.objects.get(slug='example-co')
        self.assertEqual(tenant.name, '示例科技有限公司')
        self.assertTrue(tenant.is_active)

        domain = Domain.objects.get(domain='example.fipai.cn')
        self.assertEqual(domain.tenant, tenant)
        self.assertTrue(domain.is_primary)

        admin = User.objects.get(username='example-co_admin')
        self.assertEqual(admin.email, 'admin@example.fipai.cn')
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.is_superuser)
        # 密码必须真的落成哈希，不能是明文
        self.assertNotEqual(admin.password, PASSWORD)
        self.assertTrue(admin.check_password(PASSWORD))

    def test_tenant_owner_is_the_admin_user(self):
        """用户表上没有 tenant 列 —— 归属关系挂在租户这一侧。"""
        self._create()

        tenant = Tenant.objects.get(slug='example-co')
        admin = User.objects.get(username='example-co_admin')
        self.assertEqual(tenant.owner, admin)

    def test_admin_is_an_owner_member_of_the_tenant(self):
        """光有 owner 外键不够 —— 权限判定走的是 TeamMember 里的角色。"""
        self._create()

        member = TeamMember.objects.get(tenant__slug='example-co')
        self.assertEqual(member.user.username, 'example-co_admin')
        self.assertEqual(member.role, 'owner')
        self.assertEqual(member.status, 'active')

    def test_duplicate_slug_is_rejected(self):
        self._create()
        with self.assertRaises(CommandError):
            self._create(slug='example-co', domain='other.fipai.cn')

    def test_duplicate_domain_is_rejected(self):
        self._create()
        with self.assertRaises(CommandError):
            self._create(slug='other-co', domain='example.fipai.cn')

    def test_missing_core_does_not_fail_the_command(self):
        """``core`` 不在 INSTALLED_APPS 里（本仓没有这个 app）。

        默认 Agent 建不了就跳过，但要**明确告警** —— 静默跳过会让人以为
        Agent 建好了。
        """
        output = self._create()

        self.assertIn('示例科技有限公司', output)
        self.assertIn('core.agents', output)
        self.assertTrue(Tenant.objects.filter(slug='example-co').exists())

    def test_email_defaults_to_admin_at_the_domain(self):
        stdout = StringIO()
        call_command(
            'create_tenant',
            '--name', '默认邮箱公司',
            '--slug', 'default-mail-co',
            '--domain', 'default.fipai.cn',
            '--password', PASSWORD,
            stdout=stdout,
        )

        admin = User.objects.get(username='default-mail-co_admin')
        self.assertEqual(admin.email, 'admin@default.fipai.cn')
