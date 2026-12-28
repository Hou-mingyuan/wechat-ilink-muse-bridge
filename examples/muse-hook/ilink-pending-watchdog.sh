#!/usr/bin/env bash
# 微信桥 pending 无人认领看门狗（独立 cron 调用，不依赖 worker 分发）
#
# Repo copy (examples/muse-hook/): deploy by copying this file to
# ~/hooks/scripts/ alongside ilink-watch.sh. Paths are parameterized
# (ILINK_HOOK_STATE_DIR / ILINK_BRIDGE_DIR); defaults match the other
# hook scripts. Not covered by port_from_repo.py (ilink.py only), but
# covered by `ilink.py update-to` via HOOK_SCRIPT_FILES since
# 2026-12-16 — sync by hand too when it changes.
#
# 背景：2026-11-10 20:52，用户回"安装更新"后消息在 pending 里躺了约 97 分钟
# 无人认领。hook 每 5 秒 wake，但运行时始终没派 worker 来。现有的
# stuck_alert 只管"认领了但没干完"（processing 超 10 分钟被回收才记
# 起点），"压根没人认领"这个情况本身没人报。本脚本补这个口子。
#
# 判定：pending 非空、无人认领（无 processing 文件，或 processing
# 已 stale——认领的 worker 已死）、最旧批次落地超过 5 分钟 -> 告警。
# 同一批次首报一次，仍卡着每小时复报一次；
# 队列排空或有人认领后清状态，下次重新算。
#
# 年龄信号用 pending 文件的 mtime：认领用 mv，mtime 保留为落盘时间，
# 未认领时 mtime 就是批次落地时间（与 hook 的 stale-recovery 同一语义）。
# 不读消息正文，不碰队列文件，只读。
set -euo pipefail

STATE_DIR=${ILINK_HOOK_STATE_DIR:-${ILINK_HOOK_STATE:-$HOME/hooks/state}}
BRIDGE=${ILINK_BRIDGE_DIR:-$HOME/workspace/wechat-bridge}
PENDING=$STATE_DIR/ilink-pending.json
PROC=$STATE_DIR/ilink-processing.json
WSTATE=${PENDING_WATCHDOG_STATE:-$BRIDGE/pending-watchdog-state.json}
THRESHOLD=${PENDING_WATCHDOG_THRESHOLD:-300}   # 秒，默认 5 分钟
REPEAT=${PENDING_WATCHDOG_REPEAT:-3600}        # 秒，复报间隔，默认 1 小时
NOW=$(date +%s)

# 队列不存在或为空 -> 清状态，安静退出
if [ ! -s "$PENDING" ]; then
  printf '{"batch":"","last_alert":0}\n' > "$WSTATE.tmp.$$" && mv "$WSTATE.tmp.$$" "$WSTATE"
  exit 0
fi

# 严格结构校验：损坏文件不归我管（hook 会隔离并打 PENDING_CORRUPT），
# 绝不当成空队列清状态、也绝不误报
if ! jq -e 'type == "object" and (.msgs | type == "array")' "$PENDING" >/dev/null 2>&1; then
  exit 0
fi
COUNT=$(jq '[.msgs[]?] | length' "$PENDING" 2>/dev/null || echo 0)
if [ "${COUNT:-0}" -eq 0 ]; then
  printf '{"batch":"","last_alert":0}\n' > "$WSTATE.tmp.$$" && mv "$WSTATE.tmp.$$" "$WSTATE"
  exit 0
fi

# 有人认领（processing 文件存在且未过期）-> 走 hook 的 stuck_alert
# 那条路，本脚本不清不报，只把本批次的告警状态清掉，防认领后还重复报。
# processing 已 stale（ctime 超阈值且 60 秒没 touch，判据同
# ilink-watch.sh 崩溃回收）= 认领的 worker 已死，不能再退出装没事，
# 否则卡死批次 + pending 新批次一起永久无人报（2026-12-28 实发）。
STALE_PROC_MIN=${ILINK_STALE_PROC_MIN:-10}
case "$STALE_PROC_MIN" in ''|*[!0-9]*) STALE_PROC_MIN=10 ;; esac
if [ -f "$PROC" ]; then
  proc_mtime=$(stat -c %Y "$PROC" 2>/dev/null || echo 0)
  if [ -z "$(find "$PROC" -cmin +"$STALE_PROC_MIN" 2>/dev/null || true)" ] \
     || [ $((NOW - proc_mtime)) -lt 60 ]; then
    printf '{"batch":"","last_alert":0}\n' > "$WSTATE.tmp.$$" && mv "$WSTATE.tmp.$$" "$WSTATE"
    exit 0
  fi
fi

MTIME=$(stat -c %Y "$PENDING" 2>/dev/null || echo "$NOW")
AGE=$((NOW - MTIME))
if [ "$AGE" -lt "$THRESHOLD" ]; then
  exit 0
fi

BATCH="${MTIME}-${COUNT}"
LAST_ALERT=0
LAST_BATCH=""
if [ -s "$WSTATE" ]; then
  LAST_ALERT=$(jq -r '.last_alert // 0' "$WSTATE" 2>/dev/null || echo 0)
  LAST_BATCH=$(jq -r '.batch // ""' "$WSTATE" 2>/dev/null || echo "")
fi
if [ "$LAST_BATCH" = "$BATCH" ] && [ $((NOW - LAST_ALERT)) -lt "$REPEAT" ]; then
  exit 0
fi

printf '{"batch":"%s","last_alert":%s}\n' "$BATCH" "$NOW" > "$WSTATE.tmp.$$" && mv "$WSTATE.tmp.$$" "$WSTATE"
MINUTES=$((AGE / 60))
echo "PENDING_UNCLAIMED: ${COUNT} 条微信消息在 pending 里躺了 ${MINUTES} 分钟无人认领（批次 ${BATCH}）"
