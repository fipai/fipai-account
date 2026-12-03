"""discovery 文档必须和这台机器上真实跑的东西对得上。

**踩过的坑**：文档里写死了 ``/api/auth/authorize/`` 和 ``/api/auth/token/`` ——
**这两个路径根本不存在**。照着文档接的客户端只会拿到 404，还以为是自己配错了。
另一头，``grant_types_supported`` 声明只跑 Authorization Code，而
django-oauth-toolkit 的默认配置里 implicit 和 password 都还开着 ——
文档说一套，服务端是另一套。

锁住的契约：

1. 文档里广告的端点**必须真的存在**（打过去不能是 404）；
2. 文档里声明的 grant / response type / 客户端认证方式，
   必须和 OAuth 服务端自己的配置一致（不许各写各的）；
3. password grant 和 implicit 流不许出现 —— 它们是 OAuth 2.1 点名的反模式，
   而 discovery 文档一直声称我们跑的是 Authorization Code + PKCE。
"""
import json

from django.test import TestCase


class DiscoveryDocumentTests(TestCase):
    def _document(self) -> dict:
        response = self.client.get('/.well-known/openid-configuration')
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_advertised_endpoints_exist(self):
        """文档广告的端点必须打得通 —— 404 等于告诉客户端"你配错了"。"""
        document = self._document()

        for field in ('authorization_endpoint', 'token_endpoint'):
            url = document[field]
            self.assertTrue(url, f'{field} 不能为空')
            path = url.split('https://account.fipai.cn', 1)[-1]
            response = self.client.get(path)
            self.assertNotEqual(
                response.status_code, 404,
                f'{field} 指向的 {path} 不存在 —— 照着文档接的客户端只会拿到 404',
            )

    def test_endpoints_are_built_from_the_real_mount_points(self):
        document = self._document()
        self.assertEqual(
            document['authorization_endpoint'],
            'https://account.fipai.cn/oauth/authorize/',
        )
        self.assertEqual(
            document['token_endpoint'],
            'https://account.fipai.cn/oauth/token/',
        )

    def test_document_matches_the_oauth_server_configuration(self):
        """文档和 OAuth 服务端必须说同一套话 —— 两边各写各的常量必然会漂。"""
        from oauth2_provider.settings import oauth2_settings

        document = self._document()
        self.assertEqual(
            document['grant_types_supported'],
            list(oauth2_settings.OAUTH2_GRANT_TYPES_SUPPORTED),
        )
        self.assertEqual(
            document['response_types_supported'],
            list(oauth2_settings.OAUTH2_RESPONSE_TYPES_SUPPORTED),
        )
        self.assertEqual(
            document['token_endpoint_auth_methods_supported'],
            list(oauth2_settings.OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED),
        )

    def test_no_password_grant_and_no_implicit_flow(self):
        """这两条是反模式：password 流等于把用户密码交给客户端，隐式流把令牌
        塞在 URL 里（会进浏览器历史和 Referer）。"""
        document = self._document()
        self.assertNotIn('password', document['grant_types_supported'])
        self.assertNotIn('implicit', document['grant_types_supported'])
        self.assertEqual(document['response_types_supported'], ['code'])

    def test_public_client_auth_is_not_advertised_as_the_only_option(self):
        """'none' 只在"公开客户端 + PKCE"这一种情况下成立 —— 不能当成整个服务
        的通用声明。之前文档里写死 ['none']，跟服务端实际支持的方式对不上。"""
        document = self._document()
        self.assertNotEqual(document['token_endpoint_auth_methods_supported'], ['none'])

    def test_jwt_verification_metadata_is_intact(self):
        """其它产品就是靠这两个字段验 FIP JWT 的 —— 契约层要求它们必须存在。"""
        document = self._document()
        self.assertEqual(document['issuer'], 'https://account.fipai.cn')
        self.assertEqual(
            document['jwks_uri'], 'https://account.fipai.cn/.well-known/jwks.json',
        )
        self.assertIn('id_token_signing_alg_values_supported', document)
        self.assertEqual(document['code_challenge_methods_supported'], ['S256'])

    def test_agrees_with_the_oauth_providers_own_metadata_view(self):
        """django-oauth-toolkit 自带的 RFC 8414 文档也挂在同一台机器上 ——
        两份文档对同一个服务说法不一致，比只错一份更难查。"""
        from oauth2_provider.settings import oauth2_settings

        response = self.client.get('/oauth/.well-known/oauth-authorization-server')
        self.assertEqual(response.status_code, 200)
        provider = response.json()

        document = self._document()
        self.assertEqual(
            provider['grant_types_supported'],
            list(oauth2_settings.OAUTH2_GRANT_TYPES_SUPPORTED),
        )
        self.assertEqual(
            document['grant_types_supported'],
            list(oauth2_settings.OAUTH2_GRANT_TYPES_SUPPORTED),
        )
        # 两份文档指向的授权端点必须是同一个 URL 的两种写法
        self.assertTrue(
            document['authorization_endpoint'].endswith(
                provider['authorization_endpoint'].split('/', 3)[-1],
            ),
            f"两份文档的授权端点对不上: {document['authorization_endpoint']} vs "
            f"{provider['authorization_endpoint']}",
        )

    def test_document_does_not_leak_private_material(self):
        """discovery 文档是公开的 —— 里面不能出现任何密钥材料。

        判据是"**实际的值**有没有出现"，不是"字段名里有没有 secret 字样"：
        ``client_secret_basic`` 是标准 OAuth 方法名，匹配到它是误报；
        真正要挡住的是密钥本身被塞进文档。
        """
        from django.conf import settings

        serialized = json.dumps(self._document())
        leaked = [
            getattr(settings, name, '')
            for name in ('SECRET_KEY', 'JWT_SIGNING_KEY', 'JWT_VERIFYING_KEY')
        ]
        for secret in leaked:
            if secret:
                self.assertNotIn(secret, serialized, 'discovery 文档泄露了密钥材料')

        lowered = serialized.lower()
        self.assertNotIn('private', lowered)
        self.assertNotIn('"client_secret"', lowered)
