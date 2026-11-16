#!/bin/bash
# ================================================================
# ESP 层冷辊道监控系统 - 检测引擎 v3 → v6 升级脚本
#
# 用法:
#   sudo bash upgrade-detection-v6.sh --dry-run          # 预演，不做任何变更
#   sudo bash upgrade-detection-v6.sh                    # 正式升级
#   sudo bash upgrade-detection-v6.sh --pkg-dir /path    # 指定升级包目录
#
# 升级包目录需包含（默认=脚本所在目录）:
#   comprehensive_detection_v6.py  roller_baselines.json  esp-model.service
#
# v6 相比 v3 的改进:
#   - 个体化自适应基准值预警（EMA + σ，σ封顶0.8A / k=2.5）
#   - 全局孤立森林、趋势斜率单位修复(A/s)、显式CST时区
#   - 数据库凭据改环境变量（不再硬编码密码）、SIGTERM优雅退出
#   - SSL/AE 在服务器暂关闭（无PyTorch），不影响其余检测
# ================================================================

set -euo pipefail

APP_HOME="/opt/esp-roller-monitor"
SERVICE_NAME="esp-model"
PYTHON_BIN="/usr/bin/python3"
ENV_FILE="/etc/esp-model.env"
BACKUP_DIR="${APP_HOME}-backup-$(date +%Y%m%d-%H%M%S)"

DRY_RUN=0
PKG_DIR="$(cd "$(dirname "$0")" && pwd)"

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --pkg-dir) PKG_DIR="$2"; shift 2 ;;
        *) echo "未知参数: $1"; exit 1 ;;
    esac
done

log()  { echo -e "\033[0;32m[INFO]\033[0m $1"; }
warn() { echo -e "\033[0;33m[WARN]\033[0m $1"; }
err()  { echo -e "\033[0;31m[ERROR]\033[0m $1"; }
# 执行变更类命令：dry-run 模式只打印不执行
run() {
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[DRY-RUN] $*"
    else
        "$@"
    fi
}

echo "========================================"
echo "  检测引擎升级 v3 → v6"
[ "$DRY_RUN" -eq 1 ] && echo "  *** DRY-RUN 预演模式，不做任何变更 ***"
echo "========================================"

# ---------- 1. 前置检查（只读，dry-run 也执行） ----------
if [ "$DRY_RUN" -eq 0 ] && [ "$EUID" -ne 0 ]; then
    err "正式升级请使用 root 执行"
    exit 1
fi

for f in comprehensive_detection_v6.py roller_baselines.json esp-model.service; do
    if [ ! -f "$PKG_DIR/$f" ]; then
        err "升级包缺少文件: $PKG_DIR/$f"
        exit 1
    fi
done
log "升级包文件齐全: $PKG_DIR"

if [ ! -d "$APP_HOME" ]; then
    err "部署目录不存在: $APP_HOME（请先完成基础部署）"
    exit 1
fi
if [ ! -f "$APP_HOME/meter_ledger.csv" ]; then
    err "缺少点位台账: $APP_HOME/meter_ledger.csv"
    exit 1
fi

if [ ! -x "$PYTHON_BIN" ]; then
    err "Python 解释器不存在: $PYTHON_BIN"
    exit 1
fi
log "检查 Python 依赖（numpy/pandas/sklearn/scipy/pymysql/requests）..."
if "$PYTHON_BIN" -c "import numpy, pandas, sklearn, scipy, pymysql, requests" 2>/dev/null; then
    log "依赖检查通过"
else
    err "Python 依赖缺失，请先离线安装（参考 offline-pip 流程）"
    exit 1
fi

# ---------- 2. 备份 ----------
log "备份当前引擎/基准值/服务单元到 $BACKUP_DIR"
run mkdir -p "$BACKUP_DIR"
if [ -f "$APP_HOME/comprehensive_detection_v3.py" ]; then run cp "$APP_HOME/comprehensive_detection_v3.py" "$BACKUP_DIR/"; fi
if [ -f "$APP_HOME/comprehensive_detection_v6.py" ]; then run cp "$APP_HOME/comprehensive_detection_v6.py" "$BACKUP_DIR/"; fi
if [ -f "$APP_HOME/roller_baselines.json" ]; then run cp "$APP_HOME/roller_baselines.json" "$BACKUP_DIR/"; fi
if [ -f "/etc/systemd/system/${SERVICE_NAME}.service" ]; then run cp "/etc/systemd/system/${SERVICE_NAME}.service" "$BACKUP_DIR/"; fi
if [ -f "$ENV_FILE" ]; then run cp "$ENV_FILE" "$BACKUP_DIR/esp-model.env.bak"; fi

# ---------- 3. 停止旧服务 ----------
if systemctl is-active --quiet "$SERVICE_NAME"; then
    log "停止旧检测服务 $SERVICE_NAME（v6 单元未装时旧进程可能需手动停止）"
    run systemctl stop "$SERVICE_NAME"
else
    warn "$SERVICE_NAME 未在运行"
fi
# 兜底：旧 v3 可能以 nohup 方式运行
if pgrep -f "comprehensive_detection_v3.py" >/dev/null 2>&1; then
    warn "发现 nohup 方式运行的 v3 进程，发送 SIGTERM"
    run pkill -TERM -f "comprehensive_detection_v3.py" || true
fi

# ---------- 4. 安装新引擎 ----------
log "安装 comprehensive_detection_v6.py"
run cp "$PKG_DIR/comprehensive_detection_v6.py" "$APP_HOME/"

if [ -f "$APP_HOME/roller_baselines.json" ]; then
    log "服务器已有基准值文件，保留服务器版本（不用包内种子覆盖）"
else
    log "安装基准值种子文件（140 辊道，避免冷启动）"
    run cp "$PKG_DIR/roller_baselines.json" "$APP_HOME/"
fi

# ---------- 5. 服务单元与凭据 ----------
log "安装 systemd 服务单元"
run cp "$PKG_DIR/esp-model.service" "/etc/systemd/system/${SERVICE_NAME}.service"

if [ -f "$ENV_FILE" ]; then
    log "凭据文件已存在: $ENV_FILE（保留）"
else
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[DRY-RUN] 创建 $ENV_FILE（ESP_DB_HOST/PORT/USER/NAME + 交互输入 ESP_DB_PASSWORD，chmod 600）"
    else
        DB_PASS=""
        read -r -s -p "请输入数据库密码（test 用户，输入不回显）: " DB_PASS
        echo ""
        if [ -z "$DB_PASS" ]; then
            err "密码不能为空（数据库需要认证），请重新执行脚本"
            exit 1
        fi
        cat > "$ENV_FILE" << EOF
ESP_DB_HOST=10.51.190.70
ESP_DB_PORT=3306
ESP_DB_USER=test
ESP_DB_NAME=laminar_rt_db
ESP_DB_PASSWORD=${DB_PASS}
EOF
        chmod 600 "$ENV_FILE"
        log "凭据文件已创建（权限 600）"
    fi
fi

# ---------- 6. 启动 ----------
run systemctl daemon-reload
run systemctl enable "$SERVICE_NAME"
run systemctl start "$SERVICE_NAME"

# ---------- 7. 验证 ----------
if [ "$DRY_RUN" -eq 1 ]; then
    log "DRY-RUN 结束：以上为将要执行的全部变更"
    exit 0
fi

sleep 8
if systemctl is-active --quiet "$SERVICE_NAME"; then
    log "服务已启动，最近日志："
    journalctl -u "$SERVICE_NAME" -n 15 --no-pager || true
    log "升级完成！引擎日志: $APP_HOME/comprehensive_detection_v6.log"
else
    err "服务启动失败，请检查: journalctl -u $SERVICE_NAME -e"
    err "回滚: cp $BACKUP_DIR/comprehensive_detection_v3.py $APP_HOME/ && 恢复旧服务单元后 systemctl restart $SERVICE_NAME"
    exit 1
fi

echo ""
echo "========================================"
echo "  回滚方法（如需）:"
echo "  systemctl stop $SERVICE_NAME"
echo "  cp $BACKUP_DIR/esp-model.service /etc/systemd/system/  # 若备份了旧单元"
echo "  修改 ExecStart 指回 comprehensive_detection_v3.py"
echo "  systemctl daemon-reload && systemctl start $SERVICE_NAME"
echo "========================================"