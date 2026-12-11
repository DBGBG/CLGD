#!/bin/bash
# ================================================================
# 月报生成包装脚本（cron 实际调用本脚本）
# 职责：互斥锁、显式指定月份、超时、失败重试、产物校验、日志轮转
# 用法：
#   bash run-monthly-report.sh              # 生成上一个月
#   bash run-monthly-report.sh 2026-11      # 生成指定月份
# ================================================================
set -uo pipefail

SCRIPT_DIR="/opt/esp-roller-monitor"
LOG_DIR="${SCRIPT_DIR}/logs"
LOG="${LOG_DIR}/report_cron.log"
LOCK="${LOG_DIR}/monthly-report.lock"
PY="/usr/bin/python3"
REPORT_DIR="${SCRIPT_DIR}/reports"
MAX_LOG_BYTES=5242880

mkdir -p "$LOG_DIR" "$REPORT_DIR"

log() {
  echo "[$(date '+%F %T')] $*" >> "$LOG"
}

# 日志超过 5MB 轮转一份
if [ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt "$MAX_LOG_BYTES" ]; then
  mv -f "$LOG" "${LOG}.1"
fi

# 互斥：上一次还没跑完就跳过，避免叠加
exec 9>"$LOCK"
if ! flock -n 9; then
  log "已有月报任务在运行，本次跳过"
  exit 0
fi

TARGET_MONTH="${1:-}"
if [ -z "$TARGET_MONTH" ]; then
  TARGET_MONTH=$(date -d "$(date +%Y-%m-01) -1 month" +%Y-%m)
fi
if ! [[ "$TARGET_MONTH" =~ ^[0-9]{4}-(0[1-9]|1[0-2])$ ]]; then
  log "月份参数非法: $TARGET_MONTH（应为 YYYY-MM）"
  exit 2
fi
YY="${TARGET_MONTH%%-*}"
MM="${TARGET_MONTH##*-}"

if [ ! -x "$PY" ]; then
  log "Python 解释器不存在: $PY"
  exit 1
fi

report_ready() {
  find "$REPORT_DIR" -maxdepth 1 -name "*${YY}年${MM}月*.docx" -newermt '-3 hours' 2>/dev/null | grep -q .
}

ATTEMPT=1
while [ "$ATTEMPT" -le 2 ]; do
  log "开始生成 ${TARGET_MONTH} 月报（第 ${ATTEMPT} 次）"
  ( cd "$SCRIPT_DIR" && "$PY" -u generate_monthly_report.py --month "$TARGET_MONTH" --output docx ) >> "$LOG" 2>&1
  RC=$?
  if [ "$RC" -eq 0 ] && report_ready; then
    log "生成成功: $(ls -t "$REPORT_DIR"/*"${YY}年${MM}月"*.docx | head -1)"
    exit 0
  fi
  log "生成失败（退出码 ${RC}，产物校验未通过），第 ${ATTEMPT} 次结束"
  ATTEMPT=$((ATTEMPT + 1))
  [ "$ATTEMPT" -le 2 ] && sleep 300
done

log "❌ ${TARGET_MONTH} 月报连续两次生成失败，请人工介入"
exit 1