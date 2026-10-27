"""测试公共工具。

登录接口带 Origin/Referer 闸门（防登录 CSRF），纯 API 客户端必须自己带上
Origin，否则一律 403。测试里统一用生产同款 Origin，避免每个用例各写一遍。
"""
from rest_framework.test import APIClient

# 生产登录来源站点
LOGIN_ORIGIN = 'https://home.fipai.cn'


def origin_client(**defaults) -> APIClient:
    """返回一个自带 Origin 头的 APIClient。"""
    client = APIClient(**defaults)
    client.defaults.update({'HTTP_ORIGIN': LOGIN_ORIGIN})
    return client
