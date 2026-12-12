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
#
# 已知限制：解包是「覆盖」不是「镜像」—— 仓库里删掉的文件不会从新 release 消失。
# 脚本会列出疑似残留的 .py 文件并告警，但不自动删（无法区分它是不是运行时产物）。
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
MIGRATE_LOG_DIR=/var/log
LOCK=/var/lock/fipai-account-deploy.lock
PG_IMAGE=docker.m.daocloud.io/library/postgres:18-alpine
SMOKE_HOST=https://account.fipai.cn
# 冒烟重试：ECS 内存紧（785M 可用），gunicorn 起来可能不止 8 秒，
# 固定 sleep 会把一次好发布判成失败并回滚。
SMOKE_TRIES=30
SMOKE_INTERVAL=2

TAR=""
NAME=""
DRY_RUN=false
SKIP_BACKUP=false
ALLOW_UNHEALTHY=false
TMP_DIR=""

usage() {
  cat <<'EOF'
Usage: deploy-account.sh --tar <path.tar.gz> --name <release-name> [options]

  --tar PATH          代码包（git archive HEAD | gzip 的产物）
  --name NAME         新 release 目录名（建议 <主题>-<YYYYMMDD>-<HHMM>），只能含字母数字 . _ -
  --dry-run           只跑预检与闸门，不备份、不迁移、不翻软链、不重启
  --skip-backup       跳过数据库备份（有待应用迁移时会被拒绝）
  --allow-unhealthy   发布前生产已不健康时仍然继续（只在「发版就是为了修这个故障」时用）
  -h, --help          显示本帮助
EOF
}

log() { printf '[deploy] %s\n' "$*"; }
fail() { printf '[deploy] ERROR: %s\n' "$*" >&2; exit 1; }

# 脚本没开 set -e（回滚逻辑要自己控制），所以每个可能失败的调用都显式检查。
need_val() {
  [ $# -ge 2 ] || { printf 'ERROR: %s 后面缺值。\n' "$1" >&2; usage >&2; exit 2; }
}

while [ $# -gt 0 ]; do
  case "$1" in
    --tar) need_val "$@"; TAR="$2"; shift 2 ;;
    --name) need_val "$@"; NAME="$2"; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    --skip-backup) SKIP_BACKUP=true; shift ;;
    --allow-unhealthy) ALLOW_UNHEALTHY=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'ERROR: 未知参数 %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

[ -n "$TAR" ] && [ -n "$NAME" ] || { printf 'ERROR: --tar 与 --name 都是必填。\n' >&2; usage >&2; exit 2; }

# --name 会拼进 $RELEASES/${NAME}，随后 cp -a 和 root 的 chown -R 都作用在这个路径上。
# 不校验的话 --name "../.." 能让 chown -R 扫到 /opt/fipai-account 之外。
case "$NAME" in
  .|..|*/*|*[!A-Za-z0-9._-]*)
    fail "--name 只能含字母数字 . _ -，且不能是 . 或 ..（收到：${NAME}）" ;;
esac

audit() {
  # journal 会被 vacuum（2026-12-05 就因此查不到是谁发的），
  # 所以发布记录单独落一个不随 journal 轮转消失的文件。
  printf '%s\tuser=%s\trelease=%s\t%s\n' \
    "$(date '+%Y-%m-%d %H:%M:%S%z')" "${SUDO_USER:-$(whoami)}" "$NAME" "$*" >> "$AUDIT_LOG"
}

# 闸门/迁移以 root 跑，Python 会顺手写 root 属主的 __pycache__，
# 而服务是 User=wangsheng。禁掉字节码写入，从源头避免这件事。
export PYTHONDONTWRITEBYTECODE=1

[ "$(id -u)" -eq 0 ] || fail "必须以 root 运行。"
[ -f "$TAR" ] || fail "代码包不存在：$TAR"
[ -f "$ENV_FILE" ] || fail "环境文件不存在：$ENV_FILE"
[ -d "$RELEASES" ] || fail "releases 目录不存在：$RELEASES"

# 临时文件放在 700 的目录里：库密码会经过这里，不能落在全机可读的 /tmp。
TMP_DIR=$(mktemp -d /var/run/fipai-account-deploy-XXXXXX) || fail "建临时目录失败。"
chmod 700 "$TMP_DIR"
trap '[ -n "$TMP_DIR" ] && rm -rf "$TMP_DIR"' EXIT

# ── 代码包校验 ──────────────────────────────────────────────────────────────
# 不校验包内容的话：传错包时 tar xzf 照样成功（新目录里本来就是完整的旧代码），
# 闸门跑的是旧代码必然通过，current 指过去，冒烟也过 —— 整条链路全绿却什么都没发。
log "校验代码包"
tar tzf "$TAR" >"$TMP_DIR/tar.list" 2>/dev/null || fail "代码包读不出来（损坏，或不是 .tar.gz）。"
grep -qx 'manage.py' "$TMP_DIR/tar.list" \
  || fail "代码包顶层没有 manage.py —— 打包目录不对（在仓库根目录跑 git archive HEAD）。"
grep -qE '^/|(^|/)\.\.(/|$)' "$TMP_DIR/tar.list" \
  && fail "代码包含绝对路径或 .. 条目，拒绝解包。"
log "代码包含 $(wc -l <"$TMP_DIR/tar.list" | tr -d ' ') 个条目，manage.py 在顶层 ✓"

# ── 并发闸门 ────────────────────────────────────────────────────────────────
# 13:14 和 17:21 那两次发布互相覆盖了 current。这里用 flock 挡掉第二个。
exec 9>"$LOCK"
if ! flock -n 9; then
  fail "已有另一个发布在进行（锁 ${LOCK}）。等它结束再试。"
fi

NEW="$RELEASES/$NAME"
[ -e "$NEW" ] && fail "release 目录已存在：${NEW}（换一个 --name）"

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

# 生产本来就不健康时，冒烟必然失败，脚本会把一次正常发布判成失败并「回滚」到坏状态，
# 反而误导排查。真要发版修故障就显式加 --allow-unhealthy。
PRE_CODE=$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$SMOKE_HOST/.well-known/jwks.json" || echo 000)
if [ "$PRE_CODE" != "200" ]; then
  if [ "$ALLOW_UNHEALTHY" = true ]; then
    log "警告: 发布前生产已不健康（jwks=${PRE_CODE}），按 --allow-unhealthy 继续"
    audit "发布前生产不健康 jwks=${PRE_CODE}（--allow-unhealthy）"
  else
    fail "发布前生产已不健康（jwks 返回 ${PRE_CODE}）。先修好再发；确实要发版修故障就加 --allow-unhealthy。"
  fi
else
  log "预检: 生产当前健康 ✓"
fi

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

  # 解包是覆盖不是镜像：仓库里删掉的文件会留在新 release 里。
  # 列出来告警，但不自动删 —— 无法区分它是残留还是运行时产物。
  ( cd "$NEW" && find . -name '*.py' -not -path './.venv/*' -not -path '*/__pycache__/*' ) \
    | sed 's|^\./||' | sort >"$TMP_DIR/new.list"
  sort "$TMP_DIR/tar.list" >"$TMP_DIR/tar.sorted"
  if comm -23 "$TMP_DIR/new.list" "$TMP_DIR/tar.sorted" >"$TMP_DIR/stale.list" \
     && [ -s "$TMP_DIR/stale.list" ]; then
    log "警告: 以下 .py 不在代码包里（仓库已删但残留 / 或是运行时产物），确认后再发："
    sed 's/^/[deploy]   /' "$TMP_DIR/stale.list"
    audit "stale_py=$(tr '\n' ',' <"$TMP_DIR/stale.list")"
  fi

  # 包没带来任何改动 = 传错包或发了个寂寞，必须拦下。
  # -x '._*'：老 release 里若残留 AppleDouble，删掉它不算「包带来了改动」。
  if diff -rq -x .venv -x __pycache__ -x '._*' "$OLD_TARGET" "$NEW" >"$TMP_DIR/diff.log" 2>&1; then
    fail "解包后与当前 release 内容完全一致 —— 代码包没有带来任何改动（传错包？）。"
  fi
  log "建 release 完成，.venv 软链保留 ✓"

  GATE_DIR="$NEW"
  VENV_PY="$NEW/.venv/bin/python"
  [ -x "$VENV_PY" ] || fail "解释器不可执行：$VENV_PY"
fi

# ── 闸门（必须在翻软链之前）────────────────────────────────────────────────
set -a
. "$ENV_FILE" || fail "环境文件加载失败：$ENV_FILE"
set +a
cd "$GATE_DIR"

log "闸门: manage.py check"
"$VENV_PY" manage.py check >"$TMP_DIR/check.log" 2>&1 \
  || { tail -20 "$TMP_DIR/check.log" >&2; fail "manage.py check 未通过。"; }

log "闸门: 迁移漂移检查"
if ! "$VENV_PY" manage.py makemigrations --check --dry-run >"$TMP_DIR/drift.log" 2>&1; then
  tail -20 "$TMP_DIR/drift.log" >&2
  fail "有迁移漂移 —— 模型改了但没生成迁移。补迁移后重新打包再发。"
fi
log "闸门通过 ✓"

# 待应用迁移数是「要不要备份、要不要迁移」的唯一依据，
# 所以数据库读不到时必须失败，不能当成 0（那会静默跳过备份和迁移）。
"$VENV_PY" manage.py showmigrations --plan >"$TMP_DIR/plan.log" 2>&1 \
  || { tail -20 "$TMP_DIR/plan.log" >&2; fail "读迁移状态失败（数据库不可达？）。不猜待应用迁移数。"; }
PENDING=$(grep -c '\[ \]' "$TMP_DIR/plan.log" || true)
PENDING=${PENDING:-0}
log "待应用迁移数: $PENDING"

if [ "$DRY_RUN" = true ]; then
  log "dry-run 结束：闸门通过，待应用迁移 $PENDING 个。未做任何改动（代码包已校验）。"
  audit "dry-run 闸门通过 pending_migrations=$PENDING"
  exit 0
fi

if [ "$SKIP_BACKUP" = true ] && [ "$PENDING" -gt 0 ]; then
  fail "--skip-backup 不能与待应用迁移（$PENDING 个）同时用 —— 有迁移就必须先备份。"
fi

# ── 备份 ────────────────────────────────────────────────────────────────────
if [ "$SKIP_BACKUP" = true ]; then
  log "按 --skip-backup 跳过数据库备份"
elif [ "$PENDING" -eq 0 ]; then
  log "无待应用迁移，跳过数据库备份（schema 不变）"
else
  log "备份数据库（有迁移要应用）"
  [ -d "$BACKUP_DIR" ] || fail "备份目录不存在：$BACKUP_DIR"
  DUMP="$BACKUP_DIR/pg-pre-$NAME.dump"
  "$VENV_PY" - >"$TMP_DIR/dbinfo.txt" <<'PY' || fail "读数据库配置失败。"
import os, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "fipai.settings")
django.setup()
d = django.conf.settings.DATABASES["default"]
for k in ("NAME", "USER", "PASSWORD", "HOST", "PORT"):
    print(d.get(k) or "")
PY
  DBNAME=$(sed -n 1p "$TMP_DIR/dbinfo.txt")
  DBUSER=$(sed -n 2p "$TMP_DIR/dbinfo.txt")
  DBPASS=$(sed -n 3p "$TMP_DIR/dbinfo.txt")
  DBHOST=$(sed -n 4p "$TMP_DIR/dbinfo.txt")
  DBPORT=$(sed -n 5p "$TMP_DIR/dbinfo.txt")

  # 本机 pg_dump 是 15.18，RDS 是 18.6 —— 版本不匹配直接 aborting。
  # 优先用 docker 里的 pg18 客户端；没有镜像时退回本机 pg_dump（会失败，那就先拉镜像）。
  # 密码走环境继承而不是 `-e PGPASSWORD=xxx`：后者会进 docker 的 argv，ps aux 全机可见。
  if docker image inspect "$PG_IMAGE" >/dev/null 2>&1; then
    PGPASSWORD="$DBPASS" docker run --rm -e PGPASSWORD -v "$BACKUP_DIR":/bk "$PG_IMAGE" \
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
MIGRATE_LOG="$MIGRATE_LOG_DIR/fipai-account-deploy-$NAME.migrate.log"
if [ "$PENDING" -gt 0 ]; then
  log "应用迁移（日志: ${MIGRATE_LOG}）"
  "$VENV_PY" manage.py migrate --noinput >"$MIGRATE_LOG" 2>&1 \
    || {
      tail -20 "$MIGRATE_LOG" >&2
      fail "迁移失败。current 未切换、服务仍跑旧代码，但库可能停在半迁移状态 —— 按 $MIGRATE_LOG 逐条核对已应用的迁移，必要时用备份 $BACKUP_DIR/pg-pre-$NAME.dump 恢复。"
    }
  tail -5 "$MIGRATE_LOG"
  chown -R "$RUN_USER:$RUN_USER" "$NEW"
else
  log "无待应用迁移，跳过 migrate"
fi

# ── 翻软链 + 重启 ───────────────────────────────────────────────────────────
# flock 挡不住手工翻软链的人，所以翻之前再确认一次 current 没被别人动过。
NOW_TARGET="$(readlink -f "$CURRENT" 2>/dev/null || true)"
[ "$NOW_TARGET" = "$OLD_TARGET" ] \
  || fail "发布期间 current 被别人改过（现在指向 ${NOW_TARGET}）。放弃发布，未重启服务。"

# .prev 先写：崩在两条 ln 之间时，手工回滚点仍然指向「我们从哪来」。
log "翻软链: current -> $NEW"
ln -sfn "$OLD_TARGET" "$PREV" || fail "翻 .prev 软链失败。"
ln -sfn "$NEW" "$CURRENT" || fail "翻 current 软链失败。"
NOW_TARGET="$(readlink -f "$CURRENT" 2>/dev/null || true)"
if [ "$NOW_TARGET" != "$NEW" ]; then
  ln -sfn "$OLD_TARGET" "$CURRENT"
  fail "current 软链没指向新 release（实际：${NOW_TARGET}），已恢复原指向，未重启服务。"
fi

log "重启 $SERVICE"
# 重启失败不直接 fail：current 已经指向新代码了，必须走同一条冒烟/回滚路径，
# 否则服务躺着而脚本报个「重启失败」就退出。
systemctl restart "$SERVICE" || log "警告: systemctl restart 返回非零，继续冒烟确认"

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

# 服务起来可能要十几秒，重试而不是固定 sleep 8。
smoke_retry() {
  local i out=""
  for i in $(seq 1 "$SMOKE_TRIES"); do
    if out=$(smoke 2>&1); then return 0; fi
    sleep "$SMOKE_INTERVAL"
  done
  printf '%s' "$out"
  return 1
}

rollback() {
  local reason
  reason=$(printf '%s' "$1" | tr '\n\t' '  ')
  log "回滚: current -> $OLD_TARGET"
  ln -sfn "$OLD_TARGET" "$CURRENT" || log "警告: 回滚翻软链失败"
  systemctl restart "$SERVICE" || log "警告: 回滚重启返回非零"
  # 回滚后必须复验：回滚本身也可能起不来，那时不能报「已回滚」。
  if RB_ERR=$(smoke_retry 2>&1); then
    audit "失败已回滚并验证恢复 reason=$reason"
    return 0
  fi
  audit "失败且回滚未恢复 reason=$reason rollback_err=$(printf '%s' "$RB_ERR" | tr '\n\t' '  ')"
  return 1
}

log "冒烟验证（最多重试 $SMOKE_TRIES 次）"
if ! SMOKE_ERR=$(smoke_retry 2>&1); then
  printf '[deploy] 冒烟失败: %s\n' "$SMOKE_ERR" >&2
  if rollback "$SMOKE_ERR"; then
    fail "冒烟未通过，已回滚到 $OLD_TARGET 并验证恢复。数据库未回滚 —— 若本次应用了迁移，请按 $MIGRATE_LOG 评估库状态（可能已半迁移）。"
  else
    fail "冒烟未通过，且回滚到 $OLD_TARGET 后服务仍未恢复！需要人工介入。数据库未回滚，迁移日志见 ${MIGRATE_LOG}。"
  fi
fi
log "冒烟通过 ✓"

audit "成功 from=$(basename "$OLD_TARGET") pending_migrations=$PENDING"
log "发布完成: $NEW"
log "回滚点: $PREV -> $OLD_TARGET"
