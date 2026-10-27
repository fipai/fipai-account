"""把手机号绑定到指定账号，供短信验证码登录使用。

用法:
    python manage.py bind_phone --username admin --phone 18611921226
    python manage.py bind_phone --username admin --phone 18611921226 --unbind
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from accounts.models import AccountProfile


class Command(BaseCommand):
    help = '绑定/解绑账号的手机号(短信验证码登录)'

    def add_arguments(self, parser):
        parser.add_argument('--username', required=True, help='账号 username')
        parser.add_argument('--phone', required=True, help='手机号')
        parser.add_argument(
            '--unbind', action='store_true', help='只解绑，不重新绑定'
        )

    def handle(self, *args, **options):
        User = get_user_model()
        username = options['username']
        phone = options['phone']
        unbind = options['unbind']

        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            raise CommandError(f'账号不存在: {username}')

        profile, _ = AccountProfile.objects.get_or_create(user=user)

        if unbind:
            profile.phone = None
            profile.save(update_fields=['phone'])
            self.stdout.write(self.style.SUCCESS(f'已解绑 {username} 的手机号'))
            return

        owner = AccountProfile.objects.filter(phone=phone).exclude(user=user).first()
        if owner is not None:
            raise CommandError(
                f'手机号 {phone} 已绑定到账号 {owner.user.username}，请先解绑'
            )

        profile.phone = phone
        profile.save(update_fields=['phone'])
        self.stdout.write(
            self.style.SUCCESS(f'账号 {username} 已绑定手机号 {phone}')
        )
