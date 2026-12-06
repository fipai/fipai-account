"""从 Markdown 内容源导入博客文章。

**为什么需要它**：公众号与官网博客共用一份 Markdown（`09Website/content/blog/*.md`），
但 CMS（`content.BlogPost`）在另一个仓库、另一台机器上。
`09Website/scripts/content_tool.py publish` 走 HTTP API，需要 staff JWT ——
而线上只有交互式登录（admin 密码）与产品级的 service token（scope 是
datacognis/bizgen 这类，**不是 staff**），拿不到写内容的权限。

这个命令在**账号站自己的环境里**跑，直接操作 Django ORM：
不需要任何 API 凭据，也不需要密码。

用法：

    # 在 09Website 仓库里执行（content 目录指向内容源）
    python3 09Website/scripts/content_tool.py export --format django
    # 或直接：
    python manage.py import_blog_markdown --content-dir /opt/wechat-draft/content/blog

    # 先看会做什么，不写
    python manage.py import_blog_markdown --content-dir ... --dry-run

**幂等**：按 slug 匹配。已存在则更新（可 `--skip-existing` 改为保留原样），
不存在则新建。重复执行不会产生重复文章。
"""
from __future__ import annotations

import re
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from content.models import BlogPost, PublicationStatus

# frontmatter 键 → BlogPost 字段
FIELD_MAP = {
    'title': 'title',
    'title_en': 'title_en',
    'author': 'author',
    'author_en': 'author_en',
    'category': 'category',
    'category_en': 'category_en',
    'tags': 'tags',
    'tags_en': 'tags_en',
    'cover': 'cover_image',
    'summary': 'excerpt',
    'summary_en': 'excerpt_en',
}

VALID_STATUS = {s.value for s in PublicationStatus}


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """拆分 frontmatter 与正文（与 content_tool.py 同一套规则）。"""
    if not text.startswith('---'):
        return {}, text
    end = text.find('\n---', 3)
    if end == -1:
        return {}, text
    raw = text[4:end]
    body = text[end + 4:].lstrip('\n')

    meta: dict = {}
    for line in raw.split('\n'):
        line = line.strip()
        if not line or line.startswith('#') or ':' not in line:
            continue
        key, _, value = line.partition(':')
        key = key.strip()
        value = value.strip()
        if value.startswith('[') and value.endswith(']'):
            inner = value[1:-1].strip()
            meta[key] = [v.strip().strip("'\"") for v in inner.split(',') if v.strip()]
        else:
            meta[key] = value.strip().strip("'\"")
    return meta, body


def split_english_body(body: str) -> tuple[str, str]:
    """拆出英文正文。

    内容源用 `\n---\n\n` 分隔中英文正文（见 content_tool.py 的
    load_articles）。**漏掉这一步会把英文正文写进 content 字段，
    把 content_en 写成空** —— 英文站文章就没有内容了。
    """
    marker = "\n---\n\n"
    if marker in body:
        cn, en = body.split(marker, 1)
        return cn.rstrip(), en.lstrip()
    return body, ""


class Command(BaseCommand):
    help = 'Import blog posts from the Markdown content source (09Website/content/blog).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--content-dir',
            required=True,
            help='Directory containing the Markdown files (e.g. /opt/wechat-draft/content/blog)',
        )
        parser.add_argument(
            '--site-url',
            default='https://fipai.cn',
            help='Site origin used to resolve relative asset paths (default: https://fipai.cn)',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show what would be written without touching the database',
        )
        parser.add_argument(
            '--skip-existing',
            action='store_true',
            help='Leave existing posts untouched instead of updating them',
        )
        parser.add_argument(
            '--publish-drafts',
            action='store_true',
            help='Publish posts whose frontmatter status is draft',
        )

    def handle(self, *args, **options):
        content_dir = Path(options['content_dir'])
        if not content_dir.is_dir():
            raise CommandError(f'内容目录不存在: {content_dir}')

        site = options['site_url'].rstrip('/')
        dry_run = options['dry_run']
        created = updated = skipped = 0

        for path in sorted(content_dir.glob('*.md')):
            text = path.read_text(encoding='utf-8')
            meta, body = parse_frontmatter(text)

            if not meta.get('title'):
                self.stderr.write(f'跳过 {path.name}：缺 title')
                continue

            slug = meta.get('slug') or path.stem
            status = meta.get('status', 'draft')
            if status not in VALID_STATUS:
                self.stderr.write(f'跳过 {path.name}：status 取值非法 {status}')
                continue

            fields = {}
            for src, dst in FIELD_MAP.items():
                value = meta.get(src)
                if value in (None, ''):
                    continue
                if src == 'cover':
                    # cover_image 是 URLField —— 只接受完整 URL
                    value = str(value)
                    if not value.startswith(('http://', 'https://')):
                        value = f"{site}/{value.lstrip('/')}"
                fields[dst] = value

            cn_body, en_body = split_english_body(body)
            # 去掉尾部空白 —— 内容源的文件普遍以换行结尾，而线上原始记录没有。
            # 不 strip 的话每次导入都会让内容「差一个换行」，review 时看着像改动。
            fields['content'] = cn_body.rstrip()
            if en_body:
                fields['content_en'] = en_body.rstrip()
            fields['status'] = status
            if status == PublicationStatus.PUBLISHED:
                fields['published_at'] = timezone.now()

            existing = BlogPost.objects.filter(slug=slug).first()
            if existing:
                if options['skip_existing']:
                    self.stdout.write(f'· 跳过（已存在）{slug}')
                    skipped += 1
                    continue
                if dry_run:
                    self.stdout.write(f'↻ 将更新 {slug}')
                    updated += 1
                    continue
                for key, value in fields.items():
                    setattr(existing, key, value)
                existing.save()
                self.stdout.write(self.style.SUCCESS(f'↻ 更新 {slug}'))
                updated += 1
            else:
                if dry_run:
                    self.stdout.write(f'+ 将新建 {slug}（{status}）')
                    created += 1
                    continue
                obj = BlogPost.objects.create(slug=slug, **fields)
                self.stdout.write(self.style.SUCCESS(f'+ 新建 {slug}（{obj.status}）'))
                created += 1

        verb = '将写入' if dry_run else '写入'
        self.stdout.write(
            self.style.SUCCESS(
                f'完成：{verb} 新建 {created}、更新 {updated}、跳过 {skipped}'
            )
        )
