#!/usr/bin/env bash
# iLink hybrid keeper（2 分钟跑一次的 cron 调用，不依赖 worker 分发）
#
# 一次干两件事，合在一个脚本里、省得再多一个定时任务：
#   (a) systemd unit 守门：/etc 不随 VM 保留，换 VM 会丢 unit 文件。
#       unit 不见了就从 home 备份拷回来并拉起服务；服务在但 inactive
#       就 start。正常时安静。
#   (b) pending 唤醒补位：hook 被运行时压住、几轮都没来时，pending 里
#       的消息没人认领。pending 非空、无 processing、守候 worker 不在
#       岗、批次落地超过 60 秒 -> 打印 KEEPER_WAKE（cron 输出进主聊天，
#       主 agent 派 worker 认领）。同一批次每小时最多报一次。
#       注意：cron 脚本没有 hook runtime，调不了 wake()——唤醒只能走
#       cron 输出这条路（与 pending 看门狗的告警模式相同）。
#
# 停用：touch $STATE_DIR/ilink-daemon-off 可停掉 (a) 的恢复动作（有意
# 停桥维护时用）；删掉该文件即恢复。 (b) 不受该标记影响——pending 里
# 有消息没人管时，报出来永远是对的。
#
# 环境变量（默认即生产值，沙盒测试时覆盖）：
#   ILINK_HOOK_STATE_DIR  状态目录（pending/processing/心跳都在这里）
#   ILINK_BRIDGE_DIR      桥数据目录（默认 ~/workspace/wechat-bridge）
#   ILINK_DAEMON_UNIT_SRC unit 的 home 备份（默认桥数据目录下的
#                         ilink-daemon.service，找不到时退到脚本同目录
#                         的模板）
#   ILINK_DAEMON_UNIT_PATH 目标 unit 路径（默认
#                         /etc/systemd/system/ilink-daemon.service）
#   ILINK_DAEMON_SERVICE  服务名（默认 ilink-daemon）
#   KEEPER_WAKE_AGE       唤醒阈值秒数（默认 60）
#   KEEPER_REPEAT         同一批次复报间隔秒数（默认 3600）
set -uo pipefail
# M-04 (same as ilink-watch.sh): the keeper state file is written
# via a tmp file + mv, so the umask decides its mode — 077 keeps it
# 0600. (Its content is not sensitive; this just unifies the habit.)
umask 077

STATE_DIR=${ILINK_HOOK_STATE_DIR:-${ILINK_HOOK_STATE:-$HOME/hooks/state}}
BRIDGE=${ILINK_BRIDGE_DIR:-$HOME/workspace/wechat-bridge}
SERVICE=${ILINK_DAEMON_SERVICE:-ilink-daemon}
UNIT=${ILINK_DAEMON_UNIT_PATH:-/etc/systemd/system/ilink-daemon.service}
SRC=${ILINK_DAEMON_UNIT_SRC:-$BRIDGE/ilink-daemon.service}
[ -f "$SRC" ] || SRC="$(dirname "$0")/ilink-daemon.service"
KSTATE_NOTE=$STATE_DIR/ilink-keeper-note-state.json
KSTATE_WAKE=$STATE_DIR/ilink-keeper-wake-state.json
PENDING=$STATE_DIR/ilink-pending.json
PROC=$STATE_DIR/ilink-processing.json
WARM=$STATE_DIR/ilink-warm.json
WAKE_AGE=${KEEPER_WAKE_AGE:-60}
REPEAT=${KEEPER_REPEAT:-3600}
NOW=$(date +%s)
mkdir -p "$STATE_DIR"

# Fix4 M-19: the two legs used to share one state file
# (ilink-keeper-state.json) with whole-file overwrites, so writing
# last_note reset the wake throttle and writing batch/last_wake
# reset the no-source throttle. Now leg (a) owns KSTATE_NOTE
# ({last_note, last_fail}) and leg (b) owns KSTATE_WAKE ({batch,
# last_wake}); all writes below are read-modify-write merges.
# Failure outputs (RESTORE_FAILED / RESTART_FAILED) used to print
# every 2 minutes with no throttle — they now share the REPEAT
# throttle via last_fail. KEEPER_WAKE_AGE stays 60s: raising it to
# 120s is deferred (fix4 M-20, needs production wake→claim P50/P95
# measurement first, see the fix4 report).
#
# Single-instance lock: two concurrent keeper runs used to interleave
# their state writes. No flock binary / lock failure means another
# keeper is running — exit quietly.
exec 9>"$STATE_DIR/ilink-keeper.lock"
if command -v flock >/dev/null 2>&1; then
  flock -n 9 || exit 0
fi

# State helpers: read one key (0 when missing), merge-write one key.
kget() { # kget <file> <key>
  jq -r ".$2 // 0" "$1" 2>/dev/null || echo 0
}
kset() { # kset <file> <key> <number-value>
  local f=$1 k=$2 v=$3 tmp="$1.tmp.$$"
  if [ -f "$f" ]; then
    jq --argjson v "$v" ".$k = \$v" "$f" > "$tmp" 2>/dev/null \
      || printf '{"%s":%s}\n' "$k" "$v" > "$tmp"
  else
    jq -n --argjson v "$v" "{\"$k\": \$v}" > "$tmp" 2>/dev/null \
      || printf '{"%s":%s}\n' "$k" "$v" > "$tmp"
  fi
  mv "$tmp" "$f" 2>/dev/null || true
}
kset_s() { # kset_s <file> <key> <string-value>
  local f=$1 k=$2 v=$3 tmp="$1.tmp.$$"
  if [ -f "$f" ]; then
    jq --arg v "$v" ".$k = \$v" "$f" > "$tmp" 2>/dev/null \
      || printf '{"%s":"%s"}\n' "$k" "$v" > "$tmp"
  else
    jq -n --arg v "$v" "{\"$k\": \$v}" > "$tmp" 2>/dev/null \
      || printf '{"%s":"%s"}\n' "$k" "$v" > "$tmp"
  fi
  mv "$tmp" "$f" 2>/dev/null || true
}

# --- (a) systemd unit 守门 -------------------------------------------------
if [ ! -f "$STATE_DIR/ilink-daemon-off" ]; then
  if command -v systemctl >/dev/null 2>&1; then
    if [ ! -f "$UNIT" ]; then
      if [ -f "$SRC" ]; then
        if cp "$SRC" "$UNIT" && systemctl daemon-reload \
            && systemctl enable --now "$SERVICE" >/dev/null 2>&1; then
          echo "KEEPER_RESTORED: unit $UNIT restored from $SRC, service $SERVICE started"
        else
          # Fix4 M-19: failure output shares the hourly throttle
          # (last_fail in the note state file) — unthrottled it
          # printed every 2 minutes.
          last_fail=$(kget "$KSTATE_NOTE" last_fail)
          if [ $((NOW - last_fail)) -ge "$REPEAT" ]; then
            kset "$KSTATE_NOTE" last_fail "$NOW"
            echo "KEEPER_RESTORE_FAILED: could not restore $UNIT from $SRC"
          fi
        fi
      else
        # 备份也不见了：每小时最多报一次（cron 每 2 分钟跑，别刷屏）。
        last_note=$(kget "$KSTATE_NOTE" last_note)
        if [ $((NOW - last_note)) -ge "$REPEAT" ]; then
          kset "$KSTATE_NOTE" last_note "$NOW"
          echo "KEEPER_NO_UNIT_SRC: $UNIT missing and no backup at $SRC; daemon cannot be restored"
        fi
      fi
    elif ! systemctl is-active -q "$SERVICE" 2>/dev/null; then
      if systemctl start "$SERVICE" 2>/dev/null; then
        echo "KEEPER_RESTARTED: service $SERVICE was inactive, started"
      else
        last_fail=$(kget "$KSTATE_NOTE" last_fail)
        if [ $((NOW - last_fail)) -ge "$REPEAT" ]; then
          kset "$KSTATE_NOTE" last_fail "$NOW"
          echo "KEEPER_RESTART_FAILED: service $SERVICE inactive and start failed"
        fi
      fi
    fi
  fi
  # 没有 systemctl 的环境：(a) 无意义，静默跳过，只跑 (b)。
fi

# --- (b) pending 唤醒补位 ---------------------------------------------------
# 队列不存在或为空 -> 安静退出（不清唤醒状态：下次新批次重新算）。
[ -s "$PENDING" ] || exit 0

# 严格结构校验：损坏文件不归 keeper 管（hook 会隔离并打 PENDING_CORRUPT），
# 绝不当成空队列、也绝不误报。
if ! jq -e 'type == "object" and (.msgs | type == "array")' "$PENDING" >/dev/null 2>&1; then
  exit 0
fi
COUNT=$(jq '[.msgs[]?] | length' "$PENDING" 2>/dev/null || echo 0)
[ "${COUNT:-0}" -gt 0 ] 2>/dev/null || exit 0

# 有人认领（processing 文件存在且未过期）-> hook 的 stuck_alert 那条路
# 负责，keeper 不报（只清掉本批次的唤醒状态，防认领后还重复报）。
# 但 processing 已 stale（ctime 超阈值且 60 秒没 touch，判据同
# ilink-watch.sh 的崩溃回收）说明认领的 worker 已死：不能再当“有人
# 在处理”退出，否则 pending 新批次和卡死批次一起永久无人管
# （2026-12-28 实发）。stale 时继续走下面的唤醒补位。
STALE_PROC_MIN=${ILINK_STALE_PROC_MIN:-10}
case "$STALE_PROC_MIN" in ''|*[!0-9]*) STALE_PROC_MIN=10 ;; esac
if [ -f "$PROC" ]; then
  proc_mtime=$(stat -c %Y "$PROC" 2>/dev/null || echo 0)
  if [ -z "$(find "$PROC" -cmin +"$STALE_PROC_MIN" 2>/dev/null || true)" ] \
     || [ $((NOW - proc_mtime)) -lt 60 ]; then
    kset_s "$KSTATE_WAKE" batch ""
    kset "$KSTATE_WAKE" last_wake 0
    exit 0
  fi
fi

# 守候 worker 在岗 -> 它会在数秒内自己认领，keeper 不报。
if [ -f "$WARM" ]; then
  hb=$(jq -r '.heartbeat // 0' "$WARM" 2>/dev/null || echo 0)
  until_n=$(jq -r '.until // 0' "$WARM" 2>/dev/null || echo 0)
  case "$hb" in ''|*[!0-9]*) hb=0 ;; esac
  case "$until_n" in ''|*[!0-9]*) until_n=0 ;; esac
  if [ $((NOW - hb)) -le 45 ] && [ "$until_n" -gt "$NOW" ]; then
    exit 0
  fi
fi

# Fix4 M-20: hook 心跳新鲜（60 秒内）说明 hook 刚跑过、马上会自己
# wake worker——keeper 再报就是双路派单。hook 每 5 秒跑一轮，60 秒
# 内无心跳才说明 hook 真被压住了，keeper 补位才有意义。
if [ -f "$STATE_DIR/ilink-heartbeat" ]; then
  hook_hb_age=$((NOW - $(stat -c %Y "$STATE_DIR/ilink-heartbeat" 2>/dev/null || echo 0)))
  if [ "$hook_hb_age" -le 60 ]; then
    exit 0
  fi
fi

MTIME=$(stat -c %Y "$PENDING" 2>/dev/null || echo "$NOW")
AGE=$((NOW - MTIME))
[ "$AGE" -ge "$WAKE_AGE" ] || exit 0

BATCH="${MTIME}-${COUNT}"
LAST_WAKE=$(kget "$KSTATE_WAKE" last_wake)
LAST_BATCH=$(jq -r '.batch // ""' "$KSTATE_WAKE" 2>/dev/null || echo "")
if [ "$LAST_BATCH" = "$BATCH" ] && [ $((NOW - LAST_WAKE)) -lt "$REPEAT" ]; then
  exit 0
fi

kset_s "$KSTATE_WAKE" batch "$BATCH"
kset "$KSTATE_WAKE" last_wake "$NOW"
MINUTES=$((AGE / 60))
echo "KEEPER_WAKE: ${COUNT} 条微信消息在 pending 里躺了 ${MINUTES} 分钟无人认领（hook 疑似被压住），pending_file=$PENDING"
