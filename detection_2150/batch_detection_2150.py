"""2150 批量历史回放（基于 comprehensive_detection_2150.py，独立于 ESP）

默认 DRY-RUN（不写库，只统计）；显式 --write 才写入独立表 roller_alerts_2150。
绝不写入 ESP 的 roller_alerts 表。

用法：
  python batch_detection_2150.py --start 2026-11-12 --end 2026-11-19            # 7天回放（dry-run）
  python batch_detection_2150.py --start "2026-11-18 08:00" --end "2026-11-18 20:00"
  python batch_detection_2150.py --start 2026-11-12 --end 2026-11-19 --write    # 确认后写独立表
"""
import sys
import os
import time
import argparse
import datetime
import logging

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from comprehensive_detection_2150 import (
    run_detection, DBConnector2150, CONFIG, logger,
)

DB_CONFIG = {
    'host': os.environ.get('ESP_DB_HOST', '10.51.190.70'),
    'port': int(os.environ.get('ESP_DB_PORT', '3306')),
    'user': os.environ.get('ESP_DB_USER', 'test'),
    'password': os.environ.get('ESP_DB_PASSWORD', ''),
    'database': os.environ.get('ESP_DB_NAME', 'laminar_rt_db'),
    'charset': 'utf8mb4',
}
WINDOW_MINUTES = CONFIG['window_minutes']
STEP_MINUTES = 5
BATCH_LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'batch_detection_2150.log')

_current_window_start = None


class HistoricalDBConnector2150(DBConnector2150):
    """历史回放专用：去重基于窗口时间（非 NOW()），alert_time 用历史 start_time"""

    def check_recent_alert(self, instance_name, alert_type, minutes=None):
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
                f'SELECT id FROM {self.table} WHERE instance_name = %s AND alert_type = %s '
                'AND start_time BETWEEN DATE_SUB(%s, INTERVAL %s MINUTE) '
                'AND DATE_ADD(%s, INTERVAL %s MINUTE) LIMIT 1',
                (instance_name, alert_type,
                 _current_window_start, minutes, _current_window_start, minutes))
            return cursor.fetchone() is not None
        except Exception as e:
            logger.warning(f'历史去重检查失败: {e}')
            return True

    def insert_alert(self, instance_name, alert_type, alert_time,
                     start_time, end_time, duration, description):
        self.ensure_connected()
        if not self.connection:
            return None
        try:
            cursor = self.connection.cursor()
            cursor.execute(
                f'INSERT INTO {self.table} '
                '(instance_name, alert_type, alert_time, start_time, end_time, duration, description) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s)',
                (instance_name, alert_type, start_time, start_time, end_time, duration, description))
            self.connection.commit()
            return cursor.lastrowid
        except Exception as e:
            logger.error(f'插入告警失败: {e}')
            try:
                self.connection.rollback()
            except Exception:
                self.connect()
            return None


def run_batch(start_dt, end_dt, dry_run=True):
    global _current_window_start
    window_delta = datetime.timedelta(minutes=STEP_MINUTES)
    total_windows = int((end_dt - start_dt).total_seconds() / (STEP_MINUTES * 60))

    logger.info('=' * 70)
    logger.info('2150 批量历史回放（独立引擎，不触碰 ESP 资产）')
    logger.info(f'时间范围: {start_dt} ~ {end_dt}')
    logger.info(f'窗口 {WINDOW_MINUTES} 分钟 | 步长 {STEP_MINUTES} 分钟 | 总窗口数 {total_windows}')
    logger.info(f"模式: {'DRY-RUN（不写库）' if dry_run else '写入独立表 ' + CONFIG['alert_table']}")
    logger.info('=' * 70)

    db = None
    if not dry_run:
        if not DB_CONFIG['password']:
            logger.warning('未设置 ESP_DB_PASSWORD 环境变量，使用空密码连接数据库')
        db = HistoricalDBConnector2150(DB_CONFIG)
        db.connect()
        if not db.connection:
            logger.error('数据库连接失败，退出')
            return

    stats = {'processed': 0, 'errors': 0, 'total_alerts': 0, 'by_type': {}}
    t_start = time.time()
    current_end = start_dt + datetime.timedelta(minutes=WINDOW_MINUTES)
    window_idx = 0

    while current_end <= end_dt:
        window_idx += 1
        current_start = current_end - datetime.timedelta(minutes=WINDOW_MINUTES)
        _current_window_start = current_start
        if window_idx % 100 == 0 or window_idx == 1:
            elapsed = time.time() - t_start
            pct = window_idx / total_windows * 100 if total_windows else 0
            eta = str(datetime.timedelta(seconds=int(elapsed / max(window_idx, 1) * (total_windows - window_idx))))
            logger.info(f'[进度] {window_idx}/{total_windows} ({pct:.1f}%) | '
                        f'{current_start:%m-%d %H:%M} | 累计告警 {stats["total_alerts"]} | ETA {eta}')
        try:
            result = run_detection(db, end_dt=current_end)
            stats['processed'] += 1
            if result:
                all_results, common_issues, _info = result
                for alerts in all_results.values():
                    for a in alerts:
                        stats['total_alerts'] += 1
                        stats['by_type'][a['alert_type']] = stats['by_type'].get(a['alert_type'], 0) + 1
                stats['total_alerts'] += len(common_issues)
                for ci in common_issues:
                    key = f"共性问题:{ci['issue_type']}"
                    stats['by_type'][key] = stats['by_type'].get(key, 0) + 1
        except Exception as e:
            stats['errors'] += 1
            logger.error(f'窗口 {current_start}~{current_end} 检测失败: {e}')
        current_end += window_delta
        time.sleep(0.5)

    logger.info('=' * 70)
    logger.info('2150 回放完成')
    logger.info(f'总耗时: {str(datetime.timedelta(seconds=int(time.time() - t_start)))}')
    logger.info(f'已处理窗口: {stats["processed"]} / {total_windows} | 错误窗口: {stats["errors"]}')
    logger.info(f'累计告警（含窗口重叠重复计数，写库时去重）: {stats["total_alerts"]}')
    for atype, cnt in sorted(stats['by_type'].items(), key=lambda x: -x[1]):
        logger.info(f'  {atype}: {cnt}')
    logger.info('=' * 70)
    if db:
        db.close()


def parse_datetime(s):
    for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f'无法解析时间: {s}，支持 YYYY-MM-DD 或 YYYY-MM-DD HH:MM')


def parse_args():
    parser = argparse.ArgumentParser(description='2150 批量历史回放（默认 dry-run）')
    parser.add_argument('--start', type=str, required=True, help='起始时间')
    parser.add_argument('--end', type=str, default=None, help='结束时间（默认当前）')
    parser.add_argument('--write', action='store_true',
                        help='显式写入独立表 roller_alerts_2150（默认不写库）')
    return parser.parse_args()


if __name__ == '__main__':
    args = parse_args()
    fh = logging.FileHandler(BATCH_LOG_FILE, encoding='utf-8')
    fh.setLevel(logging.INFO)
    fh.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
    logger.addHandler(fh)

    start_dt = parse_datetime(args.start)
    end_dt = parse_datetime(args.end) if args.end else datetime.datetime.now()
    if start_dt >= end_dt:
        print(f'错误: 起始时间 {start_dt} 必须早于结束时间 {end_dt}')
        sys.exit(1)
    run_batch(start_dt, end_dt, dry_run=not args.write)