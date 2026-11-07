#!/usr/bin/env bash
# 清理 /opt/fipai-account/releases 下的旧发布目录。
#
# 2026-11-05 教训（我自己删掉共享 .venv 的持有者，服务从此再也重启不了）
# 在这里是硬约束 —— 保护集合按**软链**算，不按「看起来像旧版本」算：
#
#   1) 每个 release 里的 .venv 都是软链，指向同一个共享目录
#      c9cbe43-cms-release-20261015/.venv（210MB）。那个目录不是发布目录，
#      是全平台共用的 Python 环境 —— 删了 systemd 的 ExecStart 路径就失效，
#      服务一旦重启就再也起不来。
#   2) current / .prev 指向的目录永远不删。
#   3) 任何被**任意软链**指向的 release 目录都不删（不限于 current）。
#
# 规则：
#   - 含**真实** .venv 目录的 release → 永不删除（共享环境持有者）
#   - 被软链指向的 release → 永不删除
#   - 其余 release 按目录名倒序保留最新 KEEP 个，其余删除
#   DRY_RUN=1 只打印不删除；KEEP=N 覆盖保留数量
set -uo pipefail

RELEASES_DIR="${RELEASES_DIR:-/opt/fipai-account/releases}"
KEEP="${KEEP:-5}"

[ -d "$RELEASES_DIR" ] || { echo "no such dir: $RELEASES_DIR" >&2; exit 1; }

declare -A protected=()

protect_release() {
  local path="${1:-}" rel
  [ -n "$path" ] || return 0
  case "$path" in
    "$RELEASES_DIR"/*)
      rel="${path#"$RELEASES_DIR"/}"
      rel="${rel%%/*}"
      [ -n "$rel" ] && protected["$rel"]=1
      ;;
  esac
}

# current / .prev
for c in "$RELEASES_DIR"/../current "$RELEASES_DIR"/../.prev; do
  [ -e "$c" ] || continue
  protect_release "$(readlink -m "$c")"
done

# 所有指向 releases 内目录的软链（含每个 release 里的 .venv）
while IFS= read -r link; do
  protect_release "$(readlink -m "$link")"
done < <(find "$RELEASES_DIR" -maxdepth 2 -type l)

# 含真实 .venv 目录的 release —— 共享环境持有者
for dir in "$RELEASES_DIR"/*/; do
  [ -d "${dir}.venv" ] && [ ! -L "${dir}.venv" ] && protected["$(basename "${dir%/}")"]=1
done

cd "$RELEASES_DIR" || exit 1

kept=0
# 按 mtime 倒序（= 目录被拷到服务器的先后）。
# 不用 release 名里的时间戳 —— 命名不统一：write-guard-20261107-0044 / pay-guard-20261107-0120
# 的后缀是序号不是时刻，解析出来会错。
# 一批 release 常在同一分钟被 cp 出来（mtime 相同），这只会影响「保留哪几个」，
# 不影响正确性 —— 保护集合才是关键。
while IFS= read -r name; do
  [ -n "$name" ] || continue
  dir="$RELEASES_DIR/$name"

  if [ -n "${protected[$name]:-}" ]; then
    echo "keep(protected) $name"
    continue
  fi

  kept=$((kept + 1))
  if [ "$kept" -gt "$KEEP" ]; then
    if [ "${DRY_RUN:-0}" = "1" ]; then
      echo "DRY-RUN gc $name"
    else
      rm -rf -- "$dir" && echo "$(date -Is) gc $name"
    fi
  else
    echo "keep $name"
  fi
done < <(find . -maxdepth 1 -mindepth 1 -type d -printf '%T@ %f\n' | sort -rn | cut -d' ' -f2-)
