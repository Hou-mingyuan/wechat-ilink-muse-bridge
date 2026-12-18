#!/usr/bin/env bash
# iLink 维护任务分发器（ilink-dispatch cron 每 2 分钟调用一次）
#
# Repo copy (examples/muse-hook/): deploy by copying this file to
# ~/hooks/scripts/ alongside ilink-keeper.sh / ilink-watch.sh.
# Paths are parameterized (see below); the defaults assume the
# scripts sit together in one directory and ilink.py is at
# $BRIDGE/ilink.py (or $ILINK_CLIENT when set), like ilink-watch.sh.
# Production values live in the deployed copy, not here.
# This script IS covered by `ilink.py update-to` (with --hook-dir):
# a release that changed it replaces the deployed copy, verified
# against the release-notes sha256 like ilink.py. It is NOT covered
# by port_from_repo.py, which only ports ilink.py.
#
# 背景：桥原来有 8 个独立定时任务（keeper 2 分钟、pending 看门狗 5 分钟、
# warm-typing 5 分钟、存活看门狗 15 分钟、提醒巡查 15 分钟、快照每小时、
# 事件合并每天 07:54、轮转每月 1 号），现在并成一个 cron。本脚本只负责
# “到没到时间、该跑哪个、跑完汇总”，不重写任何子任务的逻辑：
#   - keeper / pending 看门狗：直接调原脚本；
#   - warm-typing / 存活看门狗 / 轮转：直接调 ilink.py 原命令；
#   - 提醒巡查 / 快照生成 / 事件合并：要动脑子，脚本做不了，到期时只
#     打印 DUE:<task>，由 cron 的 agent 按旧规则执行，执行完 agent
#     再调本脚本 --mark-done <task> 更新时间戳。
#
# 时间门控：状态文件 $STATE_DIR/ilink-dispatch-state.json，记每个任务
# 上次跑的 epoch 秒。keeper 每轮必跑；pending 看门狗与 warm-typing
# 满 5 分钟跑；存活看门狗与提醒巡查满 15 分钟跑；快照满 1 小时跑；
# 事件合并在每天 07:54 后跑一次；轮转在每月 1 号 03:54 后跑一次。
# 状态文件丢了时全部任务视为到期、跑一次（各子任务本身都是幂等的：
# 看门狗/keeper 按自有状态去重，合并只处理 status=new，轮转只归档
# 上个月，提醒行处理完改 done）。
#
# 输出约定（cron 的 agent 按输出分流告警）：
#   - 子任务自己的输出原样透传（KEEPER_* / PENDING_UNCLAIMED /
#     WARM_TYPING_OK / NO_TOKEN / WATCHDOG_* / ROTATE_*）。
#   - 到期的动脑任务打印 DUE:<task> 一行。
#   - 子任务失败（非零退出）打印 DISPATCH_FAIL <task>: exit=<码>，
#     不堵后面的任务。
#   - 全部正常且无到期项时零输出（保持静默）。
#
# 失败隔离：每个子任务独立跑，一个失败不影响其他；脚本永不因某个
# 子任务失败而提前退出（set -u 但不用 -e）。
#
# 并发：flock 单实例锁；上一轮还没跑完时下一轮安静退出（状态时间戳
# 保证到期任务下轮还会跑，不丢）。
#
# 环境变量（默认即生产值，沙盒测试时覆盖）：
#   ILINK_HOOK_STATE_DIR     状态目录（默认 ~/hooks/state）
#   ILINK_BRIDGE_DIR         桥数据目录（默认 ~/workspace/wechat-bridge）
#   ILINK_DISPATCH_STATE_FILE 状态文件路径（默认 $STATE_DIR/ilink-dispatch-state.json）
#   ILINK_DISPATCH_KEEPER_CMD         keeper 命令（默认 bash ~/hooks/scripts/ilink-keeper.sh）
#   ILINK_DISPATCH_PENDING_WATCHDOG_CMD pending 看门狗命令（默认 bash ~/hooks/scripts/ilink-pending-watchdog.sh）
#   ILINK_DISPATCH_ILINK_PY          ilink.py 调用（默认 python3 ~/workspace/wechat-bridge/ilink.py）
#   ILINK_DISPATCH_MERGE_TARGET      事件合并的当日目标 epoch（默认当天 07:54，测试时覆盖）
#   ILINK_DISPATCH_ROTATE_TARGET     轮转的当月目标 epoch（默认当月 1 号 03:54，测试时覆盖）
set -uo pipefail

# 时区钉死上海：宿主时钟是 UTC，而每日 07:54 / 每月 1 号 03:54 的
# 目标时间是上海墙钟时间。不钉 TZ 时 `date -d "07:54:00"` 按 UTC
# 算，事件合并实际 15:54 才跑、轮转 11:54 才跑（2026-12-10 实测）。
export TZ=Asia/Shanghai

STATE_DIR=${ILINK_HOOK_STATE_DIR:-${ILINK_HOOK_STATE:-$HOME/hooks/state}}
BRIDGE=${ILINK_BRIDGE_DIR:-$HOME/workspace/wechat-bridge}
STATE_FILE=${ILINK_DISPATCH_STATE_FILE:-$STATE_DIR/ilink-dispatch-state.json}
LOCK_FILE=$STATE_DIR/ilink-dispatch.lock

# shellcheck disable=SC2206
KEEPER_CMD=(${ILINK_DISPATCH_KEEPER_CMD:-bash "$(dirname "$0")/ilink-keeper.sh"})
# shellcheck disable=SC2206
PENDING_CMD=(${ILINK_DISPATCH_PENDING_WATCHDOG_CMD:-bash "$(dirname "$0")/ilink-pending-watchdog.sh"})
# shellcheck disable=SC2206
ILINK_PY=(${ILINK_DISPATCH_ILINK_PY:-python3 "${ILINK_CLIENT:-$BRIDGE/ilink.py}"})

NOW=$(date +%s)
mkdir -p "$STATE_DIR"

TASKS="keeper pending-watchdog warm-typing watchdog reminder-watch context-refresh memory-merge chatlog-rotate"

# --- 状态文件读写（原子替换；文件损坏时视为全 0，下轮全部到期跑一次）---
state_get() {
  local v
  v=$(jq -r --arg k "$1" '.[$k] // 0' "$STATE_FILE" 2>/dev/null) || v=0
  case "$v" in ''|*[!0-9]*) v=0 ;; esac
  printf '%s' "$v"
}

state_set() {
  local tmp="$STATE_FILE.tmp.$$"
  if [ -s "$STATE_FILE" ] && jq -e 'type == "object"' "$STATE_FILE" >/dev/null 2>&1; then
    jq --arg k "$1" --argjson v "$2" '.[$k] = $v' "$STATE_FILE" > "$tmp" 2>/dev/null \
      || printf '{"%s":%s}\n' "$1" "$2" > "$tmp"
  else
    printf '{"%s":%s}\n' "$1" "$2" > "$tmp"
  fi
  mv "$tmp" "$STATE_FILE"
}

# --- 单实例锁（--mark-done 与正常分发共用同一把：state_set 的读改写
# 必须在锁内，否则分发器与 --mark-done 同时写会互相覆盖时间戳，导致
# 任务重复执行或提前再次 DUE（review 2026-12-10, round 3）。锁在
# --mark-done 分支之前拿：正常分发拿不到就安静退出（到期任务下轮再
# 跑）；--mark-done 是 agent 执行完 DUE 任务后的确认，丢了它会让任务
# 下轮重复执行，所以阻塞等锁最长 60 秒——分发轮次本身只有几秒。---
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if [ "${1:-}" = "--mark-done" ]; then
    flock -w 60 9 2>/dev/null || { echo "DISPATCH_FAIL mark-done: lock busy" >&2; exit 1; }
  else
    flock -n 9 2>/dev/null || exit 0
  fi
else
  # fix4 (review 2026-12-15, round 4, M-43): flock missing used to
  # mean "run unlocked" — a second dispatch (or a --mark-done) could
  # then interleave the state file's read-modify-write and lose a
  # timestamp. Refuse instead: the lock is the only thing
  # serializing that file.
  echo "DISPATCH_FAIL: flock not available, refusing to run unlocked" >&2
  exit 1
fi

# --- --mark-done <task>：agent 执行完 DUE 任务后更新时间戳 ---
if [ "${1:-}" = "--mark-done" ]; then
  TASK=${2:-}
  case " $TASKS " in
    *" $TASK "*) ;;
    *) echo "DISPATCH_FAIL mark-done: unknown task '$TASK'" >&2; exit 2 ;;
  esac
  state_set "$TASK" "$NOW"
  echo "DISPATCH_MARKED $TASK"
  exit 0
fi

# --- 到期判断 ---
due_interval() { # <key> <interval_seconds>
  local last
  last=$(state_get "$1")
  [ $((NOW - last)) -ge "$2" ]
}

due_after() { # <key> <target_epoch>
  local last
  last=$(state_get "$1")
  [ "$NOW" -ge "$2" ] && [ "$last" -lt "$2" ]
}

# --- 跑一个脚本型子任务：输出原样透传，失败只记一行，不堵后面 ---
run_due_task() { # <key> <cmd...>
  local key=$1; shift
  local out rc
  out=$("$@" 2>&1); rc=$?
  state_set "$key" "$NOW"
  if [ -n "$out" ]; then printf '%s\n' "$out"; fi
  if [ "$rc" -ne 0 ]; then
    echo "DISPATCH_FAIL $key: exit=$rc"
  fi
  return 0
}

# --- 每轮必跑：keeper（unit 恢复 + pending 唤醒）---
run_due_task keeper "${KEEPER_CMD[@]}"

# --- 满 5 分钟：pending 看门狗 + warm-typing ---
if due_interval pending-watchdog 300; then
  run_due_task pending-watchdog "${PENDING_CMD[@]}"
fi
if due_interval warm-typing 300; then
  run_due_task warm-typing "${ILINK_PY[@]}" warm-typing
fi

# --- 满 15 分钟：存活看门狗（脚本型）+ 提醒巡查（DUE，agent 做）---
if due_interval watchdog 900; then
  run_due_task watchdog "${ILINK_PY[@]}" watchdog
fi
if due_interval reminder-watch 900; then
  echo "DUE:reminder-watch"
fi

# --- 满 1 小时：快照生成（DUE，agent 做）---
if due_interval context-refresh 3600; then
  echo "DUE:context-refresh"
fi

# --- 每天 07:54 后：事件合并（DUE，agent 做）---
MERGE_TARGET=${ILINK_DISPATCH_MERGE_TARGET:-$(date -d "$(date +%F) 07:54:00" +%s)}
if due_after memory-merge "$MERGE_TARGET"; then
  echo "DUE:memory-merge"
fi

# --- 每月 1 号 03:54 后：轮转（脚本型）---
ROTATE_TARGET=${ILINK_DISPATCH_ROTATE_TARGET:-$(date -d "$(date +%Y-%m)-01 03:54:00" +%s)}
if due_after chatlog-rotate "$ROTATE_TARGET"; then
  run_due_task chatlog-rotate "${ILINK_PY[@]}" rotate-chatlog
fi

exit 0
