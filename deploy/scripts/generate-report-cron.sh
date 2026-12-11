#!/bin/bash
# ================================================================
# 月度报告自动生成 Cron 安装脚本
# 用法: sudo bash generate-report-cron.sh
# 效果: 每月1日凌晨2点自动生成上月月度分析报告
# ================================================================

set -e

SCRIPT_DIR="/opt/esp-roller-monitor"
LOG_DIR="${SCRIPT_DIR}/logs"
RUNNER="${SCRIPT_DIR}/run-monthly-report.sh"
LOG_FILE="${LOG_DIR}/report_cron.log"

echo "=========================================="
echo "  ESP 层冷辊道月报定时任务安装"
echo "=========================================="

# 1. 选择可用的 Python 解释器（必须能导入全部依赖）
PYTHON_BIN=""
for candidate in /usr/bin/python3 /usr/local/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
  [ -n "$candidate" ] || continue
  [ -x "$candidate" ] || continue
  if "$candidate" -c 'import pymysql, numpy, requests, docx' >/dev/null 2>&1; then
    PYTHON_BIN="$candidate"
    break
  fi
done
if [ -z "$PYTHON_BIN" ]; then
  echo "[错误] 没有找到装齐依赖(pymysql/numpy/requests/python-docx)的 python3"
  exit 1
fi
echo "[信息] 使用 Python: $PYTHON_BIN"

# 2. 检查脚本与依赖文件
for f in generate_monthly_report.py meter_ledger.csv; do
  if [ ! -f "${SCRIPT_DIR}/${f}" ]; then
    echo "[错误] 未找到 ${SCRIPT_DIR}/${f}"
    exit 1
  fi
done

# 3. 处理包装脚本（cron 只调用它）
if [ ! -f "$RUNNER" ]; then
  echo "[错误] 未找到 ${RUNNER}，请先将 run-monthly-report.sh 上传到 ${SCRIPT_DIR}"
  exit 1
fi
chmod +x "$RUNNER"
# 包装脚本内固定使用选定的解释器
sed -i "s|^PY=.*|PY=\"${PYTHON_BIN}\"|" "$RUNNER"
echo "[信息] 包装脚本: ${RUNNER} (PY=${PYTHON_BIN})"

mkdir -p "$LOG_DIR" "${SCRIPT_DIR}/reports"

# 4. 安装 cron（先在变量里定稿，避免路径回退后 Crontab 仍是旧路径）
CRON_JOB="0 2 1 * * bash ${RUNNER} >> ${LOG_FILE} 2>&1"
EXISTING_CRON=$(crontab -l 2>/dev/null | grep -v "generate_monthly_report.py" | grep -v "run-monthly-report.sh" || true)
{
  [ -n "$EXISTING_CRON" ] && echo "$EXISTING_CRON"
  echo "$CRON_JOB"
} | crontab -
echo "[信息] Cron 任务已安装"

# 5. 验证
echo ""
echo "当前 Cron 任务列表："
crontab -l | grep -v "^#"
echo ""
echo "=========================================="
echo "  安装完成！"
echo "  每月1日 02:00 将自动生成上月报告"
echo "  日志输出: ${LOG_FILE}"
echo "  手动执行: bash ${RUNNER} \$\$(date -d '\$(date +%Y-%m-01) -1 month' +%Y-%m)"
echo "  指定月份: bash ${RUNNER} 2026-11"
echo "=========================================="