"""Public OpenID discovery metadata for FIP Account JWT verification."""
import base64

from cryptography.hazmat.primitives.serialization import load_pem_public_key
from django.conf import settings
from django.http import JsonResponse
from django.urls import NoReverseMatch, reverse
from django.views.decorators.http import require_GET


def _base64url_uint(value: int) -> str:
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _public_json(data: dict, max_age: int) -> JsonResponse:
    response = JsonResponse(data)
    response["Cache-Control"] = f"public, max-age={max_age}"
    return response


def _rsa_jwk(kid: str, pem: str) -> dict:
    public_key = load_pem_public_key(pem.encode())
    numbers = public_key.public_numbers()
    return {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _base64url_uint(numbers.n),
        "e": _base64url_uint(numbers.e),
    }


@require_GET
def jwks(request):
    keys = []
    if settings.JWT_ALGORITHM == "RS256":
        keys.append(_rsa_jwk(settings.JWT_KEY_ID, settings.JWT_VERIFYING_KEY))
        for kid, pem in getattr(settings, "JWT_PREVIOUS_VERIFYING_KEYS", {}).items():
            keys.append(_rsa_jwk(kid, pem))
    return _public_json({"keys": keys}, max_age=300)


def _oauth_endpoint(view_name: str):
    """解析 OAuth 端点的真实地址。

    用 reverse 而不是写死路径 —— 端点挂在哪儿由 urls.py 决定，写死的路径
    早晚会跟实际挂载对不上。之前写死的就是 ``/api/auth/authorize/`` 和
    ``/api/auth/token/``：**这两个路径根本不存在**，照着文档接的客户端只能
    拿到 404，还以为是自己配错了。

    主机名用 ``JWT_ISSUER`` 而不是请求头 —— 整份文档的基准都应该是同一个
    issuer；用请求头来拼的话，反代没配 ``X-Forwarded-Proto`` 时会把 https
    降级成 http。
    """
    try:
        path = reverse(f"oauth2_provider:{view_name}")
    except NoReverseMatch:
        return None
    return f"{settings.JWT_ISSUER}{path}"


@require_GET
def openid_configuration(request):
    """FIP 账号系统的 discovery 文档。

    两部分：

    - **JWT 校验元数据**（issuer / jwks_uri / 签名算法）—— 其它产品靠这几个
      字段验 FIP 签发的 JWT，契约层 ``account.openapi.yaml`` 规定它们必须存在。
    - **OAuth 端点** —— 这台机器上真正存在的 OAuth 端点是 django-oauth-toolkit
      挂在 ``/oauth/`` 下的那套。端点地址从 urls 反解出来，grant / response type
      / 客户端认证方式从服务端自己的配置里读 —— 这样改了 OAuth 配置，文档不会
      跟服务端对不上（之前就是靠手写常量，两边必然会漂）。
    """
    from oauth2_provider.settings import oauth2_settings

    return _public_json(
        {
            "issuer": settings.JWT_ISSUER,
            "jwks_uri": f"{settings.JWT_ISSUER}/.well-known/jwks.json",
            "authorization_endpoint": _oauth_endpoint("authorize"),
            "token_endpoint": _oauth_endpoint("token"),
            "grant_types_supported": list(oauth2_settings.OAUTH2_GRANT_TYPES_SUPPORTED),
            "response_types_supported": list(oauth2_settings.OAUTH2_RESPONSE_TYPES_SUPPORTED),
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": [settings.JWT_ALGORITHM],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": list(
                oauth2_settings.OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED
            ),
        },
        max_age=3600,
    )
