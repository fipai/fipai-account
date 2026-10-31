"""邮件通道能力判断。

console 后端只把邮件内容打进进程日志,收件人永远拿不到。这种情况下任何
"已发送"的结论都不成立,必须当失败处理,否则用户会一直等一封不存在的邮件。
"""
from django.conf import settings


def is_console_email_backend() -> bool:
    """邮件后端是不是 console（只打日志，不真发）。"""
    backend = (getattr(settings, 'EMAIL_BACKEND', '') or '').lower()
    return backend.endswith('console.emailbackend')
