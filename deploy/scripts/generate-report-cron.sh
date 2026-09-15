#!/bin/bash
# ================================================================
# 月度报告自动生成 Cron 安装脚本
# 用法: sudo bash generate-report-cron.sh
# 效果: 每月1日凌晨2点自动生成上月月度分析报告
# ================================================================

set -e

SCRIPT_DIR="/opt/esp-roller-monitor"
LOG_DIR="${SCRIPT_DIR}/logs"
PYTHON_BIN="/root/miniconda3/bin/python"
CRON_JOB="0 2 1 * * cd ${SCRIPT_DIR} && ${PYTHON_BIN} generate_monthly_report.py --output docx >> ${LOG_DIR}/report_cron.log 2>&1"

echo "=========================================="
echo "  ESP 层冷辊道月报定时任务安装"
echo "=========================================="

# 1. 检查 Python 解释器
if [ ! -f "$PYTHON_BIN" ]; then
  # 尝试 which python3
  PYTHON_BIN=$(which python3 2>/dev/null || true)
  if [ -z "$PYTHON_BIN" ]; then
    echo "[错误] 未找到 Python 解释器，请手动指定路径"
    exit 1
  fi
  echo "[信息] 使用 Python: $PYTHON_BIN"
else
  echo "[信息] 使用 Python: $PYTHON_BIN"
fi

# 2. 检查脚本是否存在
if [ ! -f "${SCRIPT_DIR}/generate_monthly_report.py" ]; then
  echo "[错误] 未找到 ${SCRIPT_DIR}/generate_monthly_report.py"
  exit 1
fi
echo "[信息] 报告脚本: ${SCRIPT_DIR}/generate_monthly_report.py"

# 3. 创建日志目录
mkdir -p "$LOG_DIR"
echo "[信息] 日志目录: ${LOG_DIR}"

# 4. 检查并移除旧的 cron 任务（如果有）
EXISTING_CRON=$(crontab -l 2>/dev/null || true)
if echo "$EXISTING_CRON" | grep -q "generate_monthly_report.py"; then
  echo "[信息] 发现已有的月报定时任务，正在更新..."
  EXISTING_CRON=$(echo "$EXISTING_CRON" | grep -v "generate_monthly_report.py")
fi

# 5. 安装新的 cron 任务
NEW_CRON="${EXISTING_CRON}
${CRON_JOB}"
echo "$NEW_CRON" | crontab -
echo "[信息] Cron 任务已安装"

# 6. 验证
echo ""
echo "当前 Cron 任务列表："
crontab -l | grep -v "^#"
echo ""
echo "=========================================="
echo "  安装完成！"
echo "  每月1日 02:00 将自动生成上月报告"
echo "  日志输出: ${LOG_DIR}/report_cron.log"
echo "  手动执行: cd ${SCRIPT_DIR} && ${PYTHON_BIN} generate_monthly_report.py --output docx"
echo "=========================================="
