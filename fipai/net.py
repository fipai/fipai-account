"""请求来源相关的公共取值。

**为什么只有这一份实现**：限流要按 IP 分桶，审计日志要记来源 IP。这两处
一旦口径不同，就会出现"限流按 A 键计数、审计按 B 键记录"的情况 —— 事后想
复盘"这个 IP 到底被封了几次"就对不上了，而且迟早有人只改其中一处。
"""
from __future__ import annotations


def client_ip(request) -> str:
    """返回请求来源 IP。

    优先级不能随手换：

    - ``X-Real-IP``：nginx 用 ``proxy_set_header X-Real-IP $remote_addr`` ——
      **覆盖**式，客户端自己塞的头会被冲掉。这是唯一可信的来源。
    - ``X-Forwarded-For``：nginx 用 ``$proxy_add_x_forwarded_for`` ——
      **追加**式，客户端塞的前缀会原样留在最前面。所以只认最后一段，
      那是 nginx 记下的直接来源。取第一段等于让攻击者自己挑计数桶。
    - ``REMOTE_ADDR``：没经过代理时的兜底。

    注意：若前面还挂了 CDN / 负载均衡，这几种头拿到的都是上游地址，
    同一批用户会共用一个计数桶 —— 那种部署要按上游的真实头单独适配。
    """
    real_ip = (request.META.get('HTTP_X_REAL_IP') or '').strip()
    if real_ip:
        return real_ip

    forwarded = (request.META.get('HTTP_X_FORWARDED_FOR') or '').strip()
    if forwarded:
        last = forwarded.split(',')[-1].strip()
        if last:
            return last

    return (request.META.get('REMOTE_ADDR') or '').strip() or 'unknown'
