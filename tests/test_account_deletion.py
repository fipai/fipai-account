"""
Account Deletion Tests
"""
from django.test import TestCase
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework import status
from accounts.models import AccountDeletionRequest, TwoFactorAuth, AccountProfile
from teams.models import TeamMember
from tenants.models import Tenant

User = get_user_model()


class AccountDeletionAPITests(TestCase):
    """账户注销 API 测试"""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='13800000000',
            password='testpass123',
            email='test@example.com'
        )
        self.client.force_authenticate(user=self.user)

    def tearDown(self):
        AccountDeletionRequest.objects.filter(user=self.user).delete()
        TwoFactorAuth.objects.filter(user=self.user).delete()

    def test_request_deletion_success(self):
        """测试提交注销申请成功"""
        response = self.client.post('/api/account/request-deletion/', {
            'reason': '不再需要服务'
        })
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        data = response.json()
        self.assertTrue(data['ok'])
        self.assertIn('request_id', data)
        self.assertEqual(data['status'], 'pending')

    def test_request_deletion_duplicate(self):
        """测试重复提交注销申请被拒绝"""
        # 首次提交
        self.client.post('/api/account/request-deletion/', {
            'reason': '不再需要服务'
        })

        # 重复提交
        response = self.client.post('/api/account/request-deletion/', {
            'reason': '真的不需要了'
        })
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('已有待处理', response.json()['error'])

    def test_deletion_status_no_request(self):
        """测试无注销申请时状态查询"""
        response = self.client.get('/api/account/deletion-status/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertFalse(data['has_request'])

    def test_deletion_status_with_request(self):
        """测试有注销申请时状态查询"""
        # 创建注销申请
        self.client.post('/api/account/request-deletion/', {
            'reason': '测试原因'
        })

        response = self.client.get('/api/account/deletion-status/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertTrue(data['has_request'])
        self.assertEqual(data['status'], 'pending')
        self.assertEqual(data['reason'], '测试原因')

    def test_delete_confirm_success(self):
        """测试确认注销成功"""
        response = self.client.delete('/api/account/', {
            'password': 'testpass123'
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()['ok'])

        # 验证用户数据已匿名化
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(self.user.username.startswith('deleted_user_'))
        self.assertTrue(self.user.email.startswith('deleted_'))

        # 验证注销申请状态
        deletion = AccountDeletionRequest.objects.filter(user=self.user).first()
        self.assertEqual(deletion.status, 'completed')
        self.assertTrue(deletion.data_anonymized)

    def test_delete_confirm_wrong_password(self):
        """测试确认注销密码错误"""
        response = self.client.delete('/api/account/', {
            'password': 'wrongpassword'
        })
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('密码错误', response.json()['error'])

    def test_delete_confirm_no_password(self):
        """测试确认注销未提供密码"""
        response = self.client.delete('/api/account/')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_delete_confirm_2fa_disabled(self):
        """测试确认注销时 2FA 被禁用"""
        # 先启用 2FA
        TwoFactorAuth.objects.create(
            user=self.user,
            enabled=True,
            secret='TESTSECRET123',
            backup_codes=[]
        )

        # 确认注销
        response = self.client.delete('/api/account/', {
            'password': 'testpass123'
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # 验证 2FA 已被删除
        self.assertFalse(TwoFactorAuth.objects.filter(user=self.user).exists())


class AccountDeletionDataAnonymizationTests(TestCase):
    """账户注销数据匿名化测试"""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='13800000000',
            password='testpass123',
            email='original@example.com',
            first_name='Original',
            last_name='Name'
        )

    def test_user_data_anonymized(self):
        """测试用户数据被正确匿名化"""
        self.client.force_authenticate(user=self.user)

        response = self.client.delete('/api/account/', {
            'password': 'testpass123'
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # 重新获取用户（从数据库）
        self.user.refresh_from_db()

        self.assertFalse(self.user.is_active)
        self.assertTrue(self.user.username.startswith('deleted_user_'))
        self.assertTrue(self.user.email.startswith('deleted_'))
        self.assertEqual(self.user.first_name, '')
        self.assertEqual(self.user.last_name, '')

    def test_anonymization_preserves_audit_data(self):
        """测试匿名化保留审计数据（租户和订阅记录）"""
        self.client.force_authenticate(user=self.user)

        # 确认注销
        response = self.client.delete('/api/account/', {
            'password': 'testpass123'
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # 验证用户对象仍然存在于数据库（只是被匿名化）
        user_exists = User.objects.filter(id=self.user.id).exists()
        self.assertTrue(user_exists)

        # 验证注销申请记录
        deletion = AccountDeletionRequest.objects.get(user_id=self.user.id)
        self.assertTrue(deletion.data_anonymized)
        self.assertIsNotNone(deletion.anonymized_at)

    def test_deletion_disables_memberships(self):
        """注销后成员关系要置为 disabled。

        人已经注销了，成员列表里还挂着一个 active 成员是假的 ——
        而且留着 active 会让这个人仍然占着租户的成员名额。
        行本身要留着（审计要追溯他曾是这个租户的人）。
        """
        tenant = Tenant.objects.create(
            name='Deletion Tenant',
            slug='deletion-tenant',
            domain='deletion.example.com',
            owner=self.user,
            status='active',
            is_active=True,
            current_plan='professional',
            max_users=25,
            max_api_calls=50000,
        )
        membership = TeamMember.objects.create(
            tenant=tenant, user=self.user, role='member', status='active'
        )

        self.client.force_authenticate(user=self.user)
        response = self.client.delete('/api/account/', {'password': 'testpass123'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        membership.refresh_from_db()
        self.assertEqual(membership.status, 'disabled')
        # 行不能删 —— 审计要能追溯
        self.assertTrue(
            TeamMember.objects.filter(id=membership.id, user=self.user).exists()
        )


class AccountDeletionProfileAnonymizationTests(TestCase):
    """注销必须连个人档案一起清。

    以前只清了 User 上的字段，AccountProfile 里的真名、头像、手机号、
    微信标识全都留着 —— 而 display_name 会被 build_tenant_claims 写进
    每一个 JWT，等于注销之后真名还在继续对外发。
    """

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='13800000009',
            password='testpass123',
            email='pii@example.com',
            first_name='真名',
        )
        self.profile = AccountProfile.objects.create(
            user=self.user,
            account_type='personal',
            display_name='真名（运营）',
            avatar_url='https://example.com/avatar.png',
            phone='13900002222',
            wechat_unionid='union-pii',
            wechat_openid='open-pii',
            region='北京',
        )
        self.client.force_authenticate(user=self.user)

    def test_profile_pii_is_cleared(self):
        response = self.client.delete('/api/account/', {'password': 'testpass123'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.display_name, '')
        self.assertEqual(self.profile.avatar_url, '')
        self.assertIsNone(self.profile.phone)
        self.assertEqual(self.profile.wechat_unionid, '')
        self.assertEqual(self.profile.wechat_openid, '')
        self.assertEqual(self.profile.region, '')

    def test_deleted_display_name_leaves_the_jwt(self):
        """注销后新签的令牌里不能再有真名。"""
        import jwt as pyjwt

        from accounts.jwt import issue_token_pair

        access, _ = issue_token_pair(self.user)
        claims = pyjwt.decode(access, options={'verify_signature': False})
        self.assertEqual(claims['display_name'], '真名（运营）')

        self.client.delete('/api/account/', {'password': 'testpass123'})
        self.user.refresh_from_db()

        access_after, _ = issue_token_pair(self.user)
        claims_after = pyjwt.decode(
            access_after, options={'verify_signature': False}
        )
        self.assertNotIn('display_name', claims_after)
        self.assertTrue(claims_after['name'].startswith('deleted_user_'))


class AccountDeletionRepeatTests(TestCase):
    """注销不能反复提交、反复匿名化。

    以前确认注销用的是 get_or_create(status='pending')：碰上已完成的申请会
    又开一条新的，于是同一个账号被反复注销、反复匿名化，审计里也留下一串
    互相矛盾的记录。
    """

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='13800000001',
            password='testpass123',
            email='repeat@example.com',
        )
        self.client.force_authenticate(user=self.user)

    def test_confirm_without_prior_request_creates_one(self):
        response = self.client.delete('/api/account/', {'password': 'testpass123'})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            AccountDeletionRequest.objects.filter(user=self.user).count(), 1
        )

    def test_second_confirm_is_rejected_and_adds_no_record(self):
        first = self.client.delete('/api/account/', {'password': 'testpass123'})
        self.assertEqual(first.status_code, status.HTTP_200_OK)

        # 注销后账号已停用；这里直接挂会话，模拟还有令牌没过期。
        self.client.force_authenticate(user=self.user)
        second = self.client.delete('/api/account/', {'password': 'testpass123'})

        self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            AccountDeletionRequest.objects.filter(user=self.user).count(), 1
        )

    def test_completed_deletion_blocks_a_new_request(self):
        self.client.delete('/api/account/', {'password': 'testpass123'})
        self.client.force_authenticate(user=self.user)

        response = self.client.post('/api/account/request-deletion/', {
            'reason': '再注销一次'
        })

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            AccountDeletionRequest.objects.filter(user=self.user).count(), 1
        )

    def test_rejected_request_allows_a_new_request(self):
        AccountDeletionRequest.objects.create(
            user=self.user, reason='第一次', status='rejected'
        )

        response = self.client.post('/api/account/request-deletion/', {
            'reason': '再来一次'
        })

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            AccountDeletionRequest.objects.filter(user=self.user).count(), 2
        )

    def test_confirm_after_rejection_creates_a_new_request(self):
        AccountDeletionRequest.objects.create(
            user=self.user, reason='第一次', status='rejected'
        )

        response = self.client.delete('/api/account/', {'password': 'testpass123'})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        requests = AccountDeletionRequest.objects.filter(user=self.user).order_by('-requested_at')
        self.assertEqual(requests.count(), 2)
        self.assertEqual(requests.first().status, 'completed')
