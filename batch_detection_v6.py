"""批量历史异常检测（基于 comprehensive_detection_v6.py）

从指定起始日期到结束时间，按窗口步长逐段回放检测，
将发现的异常写入 roller_alerts 表（带去重，description 带 [v6] 版本前缀）。

v6 相对 v5 的差异：
  - 引擎改为 comprehensive_detection_v6（全局孤立森林 + 趋势单位修复 + 自编码器统计阈值等）
  - 数据库凭据从环境变量读取
  - 写入的报警 description 自动带 [v6] 前缀（由 V6 引擎 run_detection 内部添加）

用法：
  python batch_detection_v6.py --start 2026-05-01                          # 从5月至今
  python batch_detection_v6.py --start 2026-09-22 --end 2026-09-23         # 全天
  python batch_detection_v6.py --start "2026-09-22 15:00" --end "2026-09-22 23:00"  # 指定时段
  python batch_detection_v6.py --dry-run                                   # 不写库，只统计
"""
import sys
import os
import time
import argparse
import datetime
import logging

# 添加项目根目录到 path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from comprehensive_detection_v6 import (
    run_detection, DBConnector, CONFIG, logger,
)

# ==================== 配置 ====================
# v6: 凭据从环境变量读取，与 comprehensive_detection_v6.py 保持一致
DB_CONFIG = {
    'host': os.environ.get('ESP_DB_HOST', '10.51.190.70'),
    'port': int(os.environ.get('ESP_DB_PORT', '3306')),
    'user': os.environ.get('ESP_DB_USER', 'test'),
    'password': os.environ.get('ESP_DB_PASSWORD', ''),
    'database': os.environ.get('ESP_DB_NAME', 'laminar_rt_db'),
    'charset': 'utf8mb4',
}
WINDOW_MINUTES = CONFIG['window_minutes']  # 10 分钟检测窗口
STEP_MINUTES = 5                            # 5 分钟步长（与去重窗口一致）
BATCH_LOG_FILE = 'batch_detection_v6.log'

# 全局变量：当前窗口起始时间（供去重方法使用）
_current_window_start = None


# ==================== 历史回放专用 DB 子类 ====================
class HistoricalDBConnector(DBConnector):
    """继承 DBConnector，重写去重和插入逻辑以适配历史回放"""

    def check_recent_alert(self, instance_name, alert_type, minutes=None):
        """基于窗口时间去重（非 NOW()）"""
        global _current_window_start
        if _current_window_start is None:
            return super().check_recent_alert(instance_name, alert_type, minutes)

        minutes = minutes or CONFIG['db_dedup_minutes']
        self.ensure_connected()
        if not self.connection:
            return True
        try:
            cursor = self.connection.cursor()
            cursor.execute(
                "SELECT id FROM roller_alerts WHERE instance_name = %s AND alert_type = %s "
                "AND start_time BETWEEN DATE_SUB(%s, INTERVAL %s MINUTE) "
                "AND DATE_ADD(%s, INTERVAL %s MINUTE) LIMIT 1",
                (instance_name, alert_type,
                 _current_window_start, minutes,
                 _current_window_start, minutes))
            return cursor.fetchone() is not None
        except Exception as e:
            logger.warning(f"历史去重检查失败: {e}")
            return True

    def insert_alert(self, instance_name, alert_type, alert_time,
                     start_time, end_time, duration, description):
        """alert_time 使用 start_time（历史时间），而非 NOW()"""
        self.ensure_connected()
        if not self.connection:
            return None
        try:
            cursor = self.connection.cursor()
            cursor.execute(
                "INSERT INTO roller_alerts "
                "(instance_name, alert_type, alert_time, start_time, end_time, duration, description) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (instance_name, alert_type, start_time,
                 start_time, end_time, duration, description))
            self.connection.commit()
            return cursor.lastrowid
        except Exception as e:
            logger.error(f"插入告警失败: {e}")
            try:
                self.connection.rollback()
            except Exception:
                self.connect()
            return None


# ==================== 批量回放主逻辑 ====================
def run_batch(start_dt, end_dt, dry_run=False):
    """批量回放历史检测"""
    global _current_window_start

    window_delta = datetime.timedelta(minutes=STEP_MINUTES)
    total_windows = int((end_dt - start_dt).total_seconds() / (STEP_MINUTES * 60))

    logger.info("=" * 70)
    logger.info("批量历史检测 v6")
    logger.info(f"时间范围: {start_dt} ~ {end_dt}")
    logger.info(f"窗口大小: {WINDOW_MINUTES} 分钟, 步长: {STEP_MINUTES} 分钟, 总窗口数: {total_windows}")
    logger.info(f"模式: {'DRY-RUN（不写库）' if dry_run else '写入数据库'}")
    logger.info(f"预警规则: 最小持续 {CONFIG['warning_min_duration']}s, "
                f"斜率阈值 {CONFIG['warning_trend_slope']} A/s")
    logger.info(f"版本标识: description 前缀 [{CONFIG.get('detector_version', 'v6')}]")
    logger.info("=" * 70)

    # 连接数据库
    db = None
    if not dry_run:
        if not DB_CONFIG['password']:
            logger.warning("未设置 ESP_DB_PASSWORD 环境变量，使用空密码连接数据库")
        db = HistoricalDBConnector(DB_CONFIG)
        db.connect()
        if not db.connection:
            logger.error("数据库连接失败，退出")
            return

    # 统计
    stats = {
        'processed': 0, 'errors': 0, 'no_data': 0,
        'total_alerts': 0,
    }
    t_start = time.time()

    current_end = start_dt + window_delta
    window_idx = 0

    while current_end <= end_dt:
        window_idx += 1
        current_start = current_end - window_delta
        _current_window_start = current_start  # 设置全局窗口时间

        # 进度显示（每 100 个窗口或首个窗口）
        if window_idx % 100 == 0 or window_idx == 1:
            elapsed = time.time() - t_start
            pct = (window_idx / total_windows * 100) if total_windows > 0 else 0
            eta_sec = (elapsed / max(window_idx, 1)) * (total_windows - window_idx)
            eta_str = str(datetime.timedelta(seconds=int(eta_sec)))
            logger.info(
                f"[进度] {window_idx}/{total_windows} ({pct:.1f}%) | "
                f"窗口: {current_start.strftime('%m-%d %H:%M')} | "
                f"累计告警: {stats['total_alerts']} | ETA: {eta_str}"
            )

        try:
            run_detection(db, end_dt=current_end)
            stats['processed'] += 1
        except Exception as e:
            stats['errors'] += 1
            logger.error(f"窗口 {current_start}~{current_end} 检测失败: {e}")

        current_end += window_delta
        time.sleep(0.5)  # API 间隔

    # 汇总
    elapsed_total = time.time() - t_start
    logger.info("=" * 70)
    logger.info("批量检测完成")
    logger.info(f"总耗时: {str(datetime.timedelta(seconds=int(elapsed_total)))}")
    logger.info(f"已处理窗口: {stats['processed']} / {total_windows}")
    logger.info(f"错误窗口: {stats['errors']}")
    logger.info("=" * 70)

    if db:
        db.close()


# ==================== 入口 ====================
def parse_datetime(s):
    """解析日期或日期时间字符串"""
    for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"无法解析时间: {s}，支持格式: YYYY-MM-DD 或 YYYY-MM-DD HH:MM")


def parse_args():
    parser = argparse.ArgumentParser(description='批量历史异常检测 v6')
    parser.add_argument('--start', type=str, default='2026-05-01',
                        help='起始时间 (如 2026-05-01 或 2026-09-22 15:00)')
    parser.add_argument('--end', type=str, default=None,
                        help='结束时间 (默认: 当前时间)')
    parser.add_argument('--dry-run', action='store_true',
                        help='不写数据库，仅检测')
    return parser.parse_args()


if __name__ == '__main__':
    args = parse_args()

    # 额外日志文件
    fh = logging.FileHandler(BATCH_LOG_FILE, encoding='utf-8')
    fh.setLevel(logging.INFO)
    fh.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
    logger.addHandler(fh)

    start_dt = parse_datetime(args.start)
    end_dt = (parse_datetime(args.end)
              if args.end else datetime.datetime.now())

    if start_dt >= end_dt:
        print(f"错误: 起始时间 {start_dt} 必须早于结束时间 {end_dt}")
        sys.exit(1)

    run_batch(start_dt, end_dt, dry_run=args.dry_run)