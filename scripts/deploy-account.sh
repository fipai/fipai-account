#!/usr/bin/env bash
# 发布 Account 到生产：闸门 → 备份 → 迁移 → 翻软链 → 重启 → 冒烟，失败自动回滚。
#
# 为什么要有这个脚本（2026-12-05 的两起事故）：
#
#   1) 手工发布漏了迁移。`ProductKey` 加了一个枚举值没生成迁移，
#      `makemigrations --check` 会报漂移、发布闸门必然拦下 —— 但那次没人跑闸门，
#      漂移一直留在生产上，直到下一次有人跑闸门才发现。
#   2) 两次发布互相顶掉软链。13:14 发的 release 在 17:21 被另一个 release 覆盖，
#      而 journal 之后被 vacuum 过，谁发的完全查不到。
#
# 所以这个脚本把「闸门必须过」「一次只允许一个发布」「留下不随 journal 消失的记录」
# 三件事做成硬约束。
#
# 用法（在服务器上跑，需要 root）：
#   deploy-account.sh --tar /root/account-head.tar.gz --name authlimit-20261205-1315
#   deploy-account.sh --tar ... --name ... --dry-run   # 只做预检，不改任何东西
#
# 打包用 `git archive HEAD | gzip`，不要用 macOS 的 tar（AppleDouble 会落盘成 ._* 文件）。
set -uo pipefail

BASE=/opt/fipai-account
RELEASES="$BASE/releases"
CURRENT="$BASE/current"
PREV="$BASE/.prev"
BACKUP_DIR=/opt/fipai-account-backups-rollback
ENV_FILE=/etc/fipai-account-prod/runtime.env
SERVICE=fipai-account-prod.service
STAGING=fipai-account-staging.service
RUN_USER=wangsheng
AUDIT_LOG=/var/log/fipai-account-deploy.log
LOCK=/var/lock/fipai-account-deploy.lock
PG_IMAGE=docker.m.daocloud.io/library/postgres:18-alpine
SMOKE_HOST=https://account.fipai.cn

TAR=""
NAME=""
DRY_RUN=false
SKIP_BACKUP=false

usage() {
  cat <<'EOF'
Usage: deploy-account.sh --tar <path.tar.gz> --name <release-name> [options]

  --tar PATH        代码包（git archive HEAD | gzip 的产物）
  --name NAME       新 release 目录名（建议 <主题>-<YYYYMMDD>-<HHMM>）
  --dry-run         只跑预检与闸门，不备份、不迁移、不翻软链、不重启
  --skip-backup     跳过数据库备份（不推荐；仅在刚备份过且确认无迁移时用）
  -h, --help        显示本帮助
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --tar) TAR="${2:-}"; shift 2 ;;
    --name) NAME="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    --skip-backup) SKIP_BACKUP=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'ERROR: 未知参数 %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

[ -n "$TAR" ] && [ -n "$NAME" ] || { printf 'ERROR: --tar 与 --name 都是必填。\n' >&2; usage >&2; exit 2; }

log() { printf '[deploy] %s\n' "$*"; }
fail() { printf '[deploy] ERROR: %s\n' "$*" >&2; exit 1; }

audit() {
  # journal 会被 vacuum（2026-12-05 就因此查不到是谁发的），
  # 所以发布记录单独落一个不随 journal 轮转消失的文件。
  printf '%s\tuser=%s\trelease=%s\t%s\n' \
    "$(date '+%Y-%m-%d %H:%M:%S%z')" "${SUDO_USER:-$(whoami)}" "$NAME" "$*" >> "$AUDIT_LOG"
}

[ "$(id -u)" -eq 0 ] || fail "必须以 root 运行。"
[ -f "$TAR" ] || fail "代码包不存在：$TAR"
[ -f "$ENV_FILE" ] || fail "环境文件不存在：$ENV_FILE"
[ -d "$RELEASES" ] || fail "releases 目录不存在：$RELEASES"

# ── 并发闸门 ────────────────────────────────────────────────────────────────
# 13:14 和 17:21 那两次发布互相覆盖了 current。这里用 flock 挡掉第二个。
exec 9>"$LOCK"
if ! flock -n 9; then
  fail "已有另一个发布在进行（锁 $LOCK）。等它结束再试。"
fi

NEW="$RELEASES/$NAME"
[ -e "$NEW" ] && fail "release 目录已存在：$NEW（换一个 --name）"

OLD_TARGET="$(readlink -f "$CURRENT" 2>/dev/null || true)"
[ -n "$OLD_TARGET" ] || fail "current 软链不可读：$CURRENT"
log "当前 release: $OLD_TARGET"

# ── 预检 ────────────────────────────────────────────────────────────────────
# staging 与 prod 共用同一个 current 软链（只差端口），staging 在跑时翻软链
# 等于给它换代码 —— 2026-10-21 已停用，这里确认它确实没在跑。
if systemctl is-active --quiet "$STAGING"; then
  fail "$STAGING 正在运行；它与 prod 共用 $CURRENT 软链，先停掉再发布。"
fi
log "预检: staging 未运行 ✓"

AVAIL_KB=$(df -Pk "$RELEASES" | awk 'NR==2 {print $4}')
[ "${AVAIL_KB:-0}" -gt 1048576 ] || fail "磁盘可用不足 1GB（${AVAIL_KB}KB），先清理再发布。"

# ── 建新 release ────────────────────────────────────────────────────────────
# dry-run 不建目录：先在 current 上跑闸门，闸门过了也只是「能发」，
# 不该在预演时就在 releases 下留一个 39M 的目录。
if [ "$DRY_RUN" = true ]; then
  GATE_DIR="$OLD_TARGET"
  VENV_PY="$OLD_TARGET/.venv/bin/python"
  [ -x "$VENV_PY" ] || fail "解释器不可执行：$VENV_PY"
  log "dry-run：在当前 release 上跑闸门，不建目录"
else
  # 先 cp -a 当前 release 再解包覆盖：.venv 是指向共享环境的软链，
  # tar 包里没有它，必须靠 cp -a 保留 —— 丢了服务就起不来。
  # 每一步都要显式检查：脚本没开 set -e（回滚逻辑要自己控制），
  # 漏了检查的话闸门会跑在没解完包的目录上「通过」，然后把 current 指过去。
  log "建 release: $NEW"
  cp -a "$OLD_TARGET" "$NEW" || fail "复制 release 失败。"
  tar xzf "$TAR" -C "$NEW" || fail "解包失败（包损坏或格式不对）。"

  # macOS 的 bsdtar 会把扩展属性写成 AppleDouble（._xxx），GNU tar 解包时真的会落盘。
  find "$NEW" -name '._*' -type f -delete

  # 服务以 $RUN_USER 跑；root 跑迁移会留下 root 属主的 __pycache__，服务读不到。
  chown -R "$RUN_USER:$RUN_USER" "$NEW" || fail "chown 失败。"

  [ -L "$NEW/.venv" ] || fail "$NEW/.venv 不是软链 —— 共享环境被破坏了，检查 $OLD_TARGET 再重试。"
  GATE_DIR="$NEW"
  VENV_PY="$NEW/.venv/bin/python"
  [ -x "$VENV_PY" ] || fail "解释器不可执行：$VENV_PY"
  log "建 release 完成，.venv 软链保留 ✓"
fi

# ── 闸门（必须在翻软链之前）────────────────────────────────────────────────
set -a; . "$ENV_FILE"; set +a
cd "$GATE_DIR"

log "闸门: manage.py check"
"$VENV_PY" manage.py check >/tmp/deploy-check.log 2>&1 \
  || { tail -20 /tmp/deploy-check.log >&2; fail "manage.py check 未通过。"; }

log "闸门: 迁移漂移检查"
if ! "$VENV_PY" manage.py makemigrations --check --dry-run >/tmp/deploy-drift.log 2>&1; then
  tail -20 /tmp/deploy-drift.log >&2
  fail "有迁移漂移 —— 模型改了但没生成迁移。补迁移后重新打包再发。"
fi
log "闸门通过 ✓"

PENDING=$("$VENV_PY" manage.py showmigrations --plan 2>/dev/null | grep -c '\[ \]' || true)
log "待应用迁移数: ${PENDING:-0}"

if [ "$DRY_RUN" = true ]; then
  log "dry-run 结束：闸门通过，待应用迁移 ${PENDING:-0} 个。未做任何改动。"
  audit "dry-run 闸门通过 pending_migrations=${PENDING:-0}"
  exit 0
fi

# ── 备份 ────────────────────────────────────────────────────────────────────
if [ "$SKIP_BACKUP" = true ]; then
  log "按 --skip-backup 跳过数据库备份"
elif [ "${PENDING:-0}" -eq 0 ]; then
  log "无待应用迁移，跳过数据库备份（schema 不变）"
else
  log "备份数据库（有迁移要应用）"
  DUMP="$BACKUP_DIR/pg-pre-$NAME.dump"
  "$VENV_PY" - <<'PY' > /tmp/deploy-dbinfo.txt || fail "读数据库配置失败。"
import os, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "fipai.settings")
django.setup()
d = django.conf.settings.DATABASES["default"]
for k in ("NAME", "USER", "PASSWORD", "HOST", "PORT"):
    print(d.get(k) or "")
PY
  DBNAME=$(sed -n 1p /tmp/deploy-dbinfo.txt)
  DBUSER=$(sed -n 2p /tmp/deploy-dbinfo.txt)
  DBPASS=$(sed -n 3p /tmp/deploy-dbinfo.txt)
  DBHOST=$(sed -n 4p /tmp/deploy-dbinfo.txt)
  DBPORT=$(sed -n 5p /tmp/deploy-dbinfo.txt)

  # 本机 pg_dump 是 15.18，RDS 是 18.6 —— 版本不匹配直接 aborting。
  # 优先用 docker 里的 pg18 客户端；没有镜像时退回本机 pg_dump（会失败，那就先拉镜像）。
  if docker image inspect "$PG_IMAGE" >/dev/null 2>&1; then
    docker run --rm -e PGPASSWORD="$DBPASS" -v "$BACKUP_DIR":/bk "$PG_IMAGE" \
      pg_dump -h "$DBHOST" -p "$DBPORT" -U "$DBUSER" -Fc -f "/bk/pg-pre-$NAME.dump" "$DBNAME" \
      || fail "pg_dump 失败。"
  else
    PGPASSWORD="$DBPASS" pg_dump -h "$DBHOST" -p "$DBPORT" -U "$DBUSER" -Fc -f "$DUMP" "$DBNAME" \
      || fail "pg_dump 失败（本机客户端与 RDS 版本可能不匹配；docker pull $PG_IMAGE 后重试）。"
  fi
  [ -s "$DUMP" ] || fail "备份文件为空：$DUMP"
  log "备份完成: $DUMP ($(du -h "$DUMP" | cut -f1))"
  audit "备份完成 $DUMP"
fi

# ── 迁移 ────────────────────────────────────────────────────────────────────
if [ "${PENDING:-0}" -gt 0 ]; then
  log "应用迁移"
  "$VENV_PY" manage.py migrate --noinput >/tmp/deploy-migrate.log 2>&1 \
    || { tail -20 /tmp/deploy-migrate.log >&2; fail "迁移失败。当前 release 未切换，服务仍在跑旧代码。"; }
  tail -5 /tmp/deploy-migrate.log
  chown -R "$RUN_USER:$RUN_USER" "$NEW"
else
  log "无待应用迁移，跳过 migrate"
fi

# ── 翻软链 + 重启 ───────────────────────────────────────────────────────────
log "翻软链: current -> $NEW"
ln -sfn "$NEW" "$CURRENT" || fail "翻 current 软链失败。"
ln -sfn "$OLD_TARGET" "$PREV" || fail "翻 .prev 软链失败。"

log "重启 $SERVICE"
systemctl restart "$SERVICE" || fail "重启失败。"
sleep 8

# ── 冒烟验证（失败即回滚）──────────────────────────────────────────────────
smoke() {
  systemctl is-active --quiet "$SERVICE" || { echo "服务未 active"; return 1; }
  local code
  for p in /.well-known/jwks.json /.well-known/openid-configuration; do
    code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$SMOKE_HOST$p" || echo 000)
    [ "$code" = "200" ] || { echo "$p 返回 $code"; return 1; }
  done
  # 门户 SPA 跨域登录前必发预检；预检挂了浏览器就直接放弃请求。
  # 必须带 Access-Control-Request-Method —— 不带时 Django 会回 500，那是假阳性。
  code=$(curl -s -o /dev/null -m 10 -X OPTIONS \
    -H 'Origin: https://home.fipai.cn' \
    -H 'Access-Control-Request-Method: POST' \
    -H 'Access-Control-Request-Headers: content-type' \
    -w '%{http_code}' "$SMOKE_HOST/api/auth/login/" || echo 000)
  [ "$code" = "200" ] || { echo "登录预检返回 $code"; return 1; }
  return 0
}

log "冒烟验证"
if ! SMOKE_ERR=$(smoke 2>&1); then
  printf '[deploy] 冒烟失败: %s\n' "$SMOKE_ERR" >&2
  log "回滚: current -> $OLD_TARGET"
  ln -sfn "$OLD_TARGET" "$CURRENT"
  systemctl restart "$SERVICE"
  audit "失败已回滚 reason=$SMOKE_ERR"
  fail "冒烟未通过，已回滚到 $OLD_TARGET。数据库未回滚（增量迁移向后兼容）。"
fi
log "冒烟通过 ✓"

audit "成功 from=$(basename "$OLD_TARGET") pending_migrations=${PENDING:-0}"
log "发布完成: $NEW"
log "回滚点: $PREV -> $OLD_TARGET"
