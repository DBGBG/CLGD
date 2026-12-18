"""
月度分析报告生成脚本
从 MySQL + 外部电流 API 提取月度数据，调用 Ollama 生成 AI 分析报告

用法：
  python generate_monthly_report.py                    # 生成上月报告（含AI分析）
  python generate_monthly_report.py --month 2026-01    # 指定月份
  python generate_monthly_report.py --no-ai            # 不调用AI
  python generate_monthly_report.py --output docx      # 输出 Word 格式
"""
import sys
import os
import re
import argparse
import datetime
import calendar
import json
import requests
import pymysql
import numpy as np
import math
import random
import time
import io
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib import font_manager as _font_manager
    from matplotlib.ticker import MaxNLocator
    HAS_MATPLOTLIB = True
except ImportError:
    HAS_MATPLOTLIB = False

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fonts')
CHART_CJK = False


def _setup_chart_font():
    """注册中文字体（随脚本分发的 Noto Sans SC 或系统字体）。
    找不到中文字体时图表自动改用英文标签，避免渲染成方框。"""
    global CHART_CJK
    if not HAS_MATPLOTLIB:
        return
    candidates = []
    if os.path.isdir(FONT_DIR):
        candidates += [os.path.join(FONT_DIR, n) for n in sorted(os.listdir(FONT_DIR))
                       if n.lower().endswith(('.ttf', '.ttc', '.otf'))]
    candidates += ['/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
                   '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc']
    for path in candidates:
        if not os.path.exists(path):
            continue
        try:
            _font_manager.fontManager.addfont(path)
            name = _font_manager.FontProperties(fname=path).get_name()
        except Exception:
            continue
        plt.rcParams['font.sans-serif'] = [name]
        plt.rcParams['axes.unicode_minus'] = False
        CHART_CJK = True
        print(f"  图表字体: {name} ({os.path.basename(path)})")
        return
    print("  ⚠ 未找到中文字体，图表标签改用英文")


if HAS_MATPLOTLIB:
    _setup_chart_font()

DB_CONFIG = {
    'host': '10.51.190.70', 'port': 3306,
    'user': 'test', 'password': '1234',
    'database': 'laminar_rt_db', 'charset': 'utf8mb4',
    'connect_timeout': 10, 'read_timeout': 30,
}
OLLAMA_URL = 'http://127.0.0.1:11434/api/generate'
OLLAMA_MODEL = 'qwen3.5:4b'
# 单段生成超时（秒）；9b 在纯 CPU 上单段约 590s，可经环境变量调大做 A/B
OLLAMA_TIMEOUT = int(os.environ.get('OLLAMA_TIMEOUT', '900'))
BACKEND_URL = 'http://localhost:8080'
REPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'reports')
GROUP_SIZES = {'G1': 48, 'G2': 46, 'G3': 46}
QUERY_API = 'https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/queryByAttrIds?appKey=240622160158015900001'

import csv as _csv
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EXCEED_K = 3.0          # 越限判定：current > baseline + 3σ
LINE_NAME = '1#ESP'     # 本报告只统计 1#ESP；2150 是独立产线


def _load_ledger(path=None):
    """加载 1#ESP 辊道台账（已剔除 ZS 转速点）。
    发现 2150 或其他产线的点位时直接报错退出，避免两条产线的数据混在一起。"""
    path = path or os.path.join(BASE_DIR, 'meter_ledger.csv')
    esp = {}
    foreign = []
    with open(path, encoding='utf-8') as f:
        for row in _csv.DictReader(f):
            name = (row.get('instance_name') or '').strip()
            aid = (row.get('attr_id') or '').strip()
            gdmc = (row.get('GDMC') or '').strip()
            if not name or not aid:
                continue
            if gdmc.upper() == 'ZS':      # 转速点位，不属于辊道电流监测范围
                continue
            if gdmc.upper().startswith('1ESP'):
                esp[name] = int(aid)
            else:
                foreign.append('%s(%s)' % (name, gdmc or '?'))
    if foreign:
        raise SystemExit(
            '台账 %s 含非 1#ESP 点位 %d 个（示例：%s）。\n'
            '本报告只处理 1#ESP；2150 产线使用独立台账 detection_2150/meter_ledger_2150.csv '
            '和独立检测模型，不得混入。请上传 145 行的 1#ESP 台账后重试。'
            % (os.path.basename(path), len(foreign), '、'.join(foreign[:5])))
    if not esp:
        raise SystemExit('台账 %s 中没有 1#ESP 辊道点位，请检查文件内容。'
                         % os.path.basename(path))
    return esp


_ATTR_MAP = _load_ledger()


def _load_baselines():
    """加载检测引擎维护的个体化基准值（baseline/std），用于越限率与偏离度计算。"""
    path = os.path.join(BASE_DIR, 'roller_baselines.json')
    if not os.path.exists(path):
        print('  ⚠ 未找到 roller_baselines.json，越限率与基线偏离度不可用')
        return {}
    try:
        with open(path, encoding='utf-8') as f:
            raw = json.load(f)
    except Exception as exc:
        print(f'  ⚠ 基准值读取失败: {exc}')
        return {}
    out = {}
    for name, item in raw.items():
        try:
            base = float(item.get('baseline'))
            std = float(item.get('std') or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if base > 0:
            out[name] = {
                'baseline': base,
                'std': std,
                'total_samples': item.get('total_samples', 0),
                'last_update': item.get('last_update', ''),
                'is_cold_start': bool(item.get('is_cold_start')),
            }
    return out


BASELINES = _load_baselines()


def get_month_range(year, month):
    start = datetime.datetime(year, month, 1)
    end = datetime.datetime(year + (1 if month == 12 else 0), (1 if month == 12 else month + 1), 1)
    return start, end


def instance_to_group(name):
    m = re.match(r'^LcRt(\d+)$', name, re.IGNORECASE)
    if not m:
        return None, None
    idx = int(m.group(1))
    offset = 0
    for grp, size in GROUP_SIZES.items():
        if idx <= offset + size:
            return grp, idx - offset
        offset += size
    return None, None


def roller_number(name):
    m = re.match(r'^LcRt(\d+)$', name, re.IGNORECASE)
    return int(m.group(1)) if m else 0


# ==================== 数据库查询 ====================
def query_monthly_data(start, end):
    """查询指定月份的报警数据。
    按 LcRt 前缀限定，只取 1#ESP 辊道；2150 产线的点位名称为 R2150*，
    即使误写入 roller_alerts 也不会进入本报告。"""
    conn = pymysql.connect(**DB_CONFIG)
    cursor = conn.cursor(pymysql.cursors.DictCursor)
    fmt = '%Y-%m-%d %H:%M:%S'
    s, e = start.strftime(fmt), end.strftime(fmt)
    try:
        cursor.execute(
            "SELECT id, instance_name, alert_type, alert_time, start_time, end_time, "
            "duration, description, status FROM roller_alerts "
            "WHERE start_time >= %s AND start_time < %s AND duration >= 3 "
            "AND instance_name LIKE 'LcRt%%' ORDER BY start_time", (s, e))
        alerts = cursor.fetchall()

        cursor.execute(
            "SELECT alert_type, COUNT(*) as cnt, AVG(duration) as avg_dur, "
            "MAX(duration) as max_dur, SUM(duration) as total_dur "
            "FROM roller_alerts WHERE start_time >= %s AND start_time < %s AND duration >= 3 "
            "AND instance_name LIKE 'LcRt%%' GROUP BY alert_type ORDER BY cnt DESC", (s, e))
        type_stats = cursor.fetchall()

        cursor.execute(
            "SELECT instance_name, COUNT(*) as cnt, "
            "SUM(CASE WHEN alert_type LIKE '%%跳闸%%' THEN 1 ELSE 0 END) as trip_cnt, "
            "SUM(CASE WHEN alert_type LIKE '%%卡阻%%' THEN 1 ELSE 0 END) as block_cnt, "
            "SUM(CASE WHEN alert_type LIKE '%%趋势%%' OR alert_type LIKE '%%预警%%' THEN 1 ELSE 0 END) as trend_cnt, "
            "AVG(duration) as avg_dur, MAX(duration) as max_dur "
            "FROM roller_alerts WHERE start_time >= %s AND start_time < %s AND duration >= 3 "
            "AND instance_name LIKE 'LcRt%%' GROUP BY instance_name ORDER BY cnt DESC", (s, e))
        device_stats = cursor.fetchall()

        cursor.execute(
            "SELECT DATE(start_time) as day, COUNT(*) as cnt FROM roller_alerts "
            "WHERE start_time >= %s AND start_time < %s AND duration >= 3 "
            "AND instance_name LIKE 'LcRt%%' GROUP BY day ORDER BY day", (s, e))
        daily_stats = cursor.fetchall()

        cursor.execute(
            "SELECT HOUR(start_time) as hr, COUNT(*) as cnt FROM roller_alerts "
            "WHERE start_time >= %s AND start_time < %s AND duration >= 3 "
            "AND instance_name LIKE 'LcRt%%' GROUP BY hr ORDER BY hr", (s, e))
        hourly_stats = cursor.fetchall()

        cursor.execute(
            "SELECT COUNT(*) as cnt FROM roller_alerts "
            "WHERE start_time >= %s AND start_time < %s AND duration >= 3 AND status = 'confirmed' "
            "AND instance_name LIKE 'LcRt%%'", (s, e))
        confirmed = cursor.fetchone()['cnt']

        return {
            'alerts': alerts, 'total': len(alerts),
            'type_stats': type_stats, 'device_stats': device_stats,
            'daily_stats': daily_stats, 'hourly_stats': hourly_stats,
            'confirmed': confirmed, 'unconfirmed': len(alerts) - confirmed,
        }
    finally:
        cursor.close()
        conn.close()


def _get_prev_month(year, month):
    """计算上个月的年月"""
    if month == 1:
        return year - 1, 12
    return year, month - 1


def build_comparison(current, prev):
    """构建环比对比数据"""
    def _safe(cur, prv):
        if prv == 0:
            return 'N/A' if cur == 0 else '新增'
        pct = (cur - prv) / prv * 100
        return f"{'↑' if pct > 0 else '↓'}{abs(pct):.1f}%"
    return {
        'total': _safe(current['total'], prev['total']),
        'total_cur': current['total'],
        'total_prev': prev['total'],
        'type_total': _safe(current['total'], prev['total']),
        'confirmed': current['confirmed'],
        'confirmed_prev': prev['confirmed'],
        'avg_dur_cur': sum(a['duration'] for a in current['alerts']) / max(current['total'], 1),
        'avg_dur_prev': sum(a['duration'] for a in prev['alerts']) / max(prev['total'], 1),
    }


# ==================== EHM 设备数据 ====================
def fetch_ehm_stats():
    """从后端 Node.js 服务获取 EHM 真实更换/设备状态数据"""
    print("  正在获取 EHM 设备更换数据...")
    try:
        # 更换统计（按产线过滤，避免混入其他 ESP 产线）
        resp = requests.get(f'{BACKEND_URL}/api/stats/replace', params={'line': LINE_NAME}, timeout=90)
        if resp.status_code != 200:
            print(f"  ⚠ 更换统计接口返回 {resp.status_code}")
            replace_data = None
        else:
            d = resp.json()
            replace_data = d.get('data') if str(d.get('code')) == '0' else None

        # 设备状态概览
        resp2 = requests.get(f'{BACKEND_URL}/api/roller-status', params={'line': LINE_NAME}, timeout=90)
        if resp2.status_code != 200:
            print(f"  ⚠ 设备状态接口返回 {resp2.status_code}")
            status_data = None
        else:
            d2 = resp2.json()
            status_data = d2.get('data') if str(d2.get('code')) == '0' else None

        if replace_data or status_data:
            roll_online = replace_data.get('rollOnline', 0) if replace_data else 0
            motor_online = replace_data.get('motorOnline', 0) if replace_data else 0
            roll_replaced = replace_data.get('rollReplacedMonth', 0) if replace_data else 0
            motor_replaced = replace_data.get('motorReplacedMonth', 0) if replace_data else 0
            roll_warn = replace_data.get('rollWarn', 0) if replace_data else 0
            roll_over = replace_data.get('rollOver', 0) if replace_data else 0
            motor_warn = replace_data.get('motorWarn', 0) if replace_data else 0
            motor_over = replace_data.get('motorOver', 0) if replace_data else 0
            print(f"  ✅ EHM 数据: {roll_online} 辊道在线, {motor_online} 电机在线")
            print(f"     本月更换: 辊道 {roll_replaced}, 电机 {motor_replaced}")
            print(f"     预警: 辊道 {roll_warn}, 电机 {motor_warn}")
            print(f"     超期: 辊道 {roll_over}, 电机 {motor_over}")

            # 从 roller-status 获取异常设备明细
            abnormal_rollers = []
            if status_data and status_data.get('rows'):
                for r in status_data['rows']:
                    roll_s = r.get('roll_status')
                    motor_s = r.get('motor_status')
                    if roll_s in ('超期', '预警') or motor_s in ('超期', '预警'):
                        abnormal_rollers.append({
                            'grp': r.get('grp', ''),
                            'seq': r.get('seq', ''),
                            'roll_status': roll_s or '-',
                            'roll_ratio': r.get('roll_ratio'),
                            'roll_days': r.get('roll_days'),
                            'motor_status': motor_s or '-',
                            'motor_ratio': r.get('motor_ratio'),
                            'motor_days': r.get('motor_days'),
                            'mileage': r.get('mileage'),
                        })
            # 按严重程度排序：超期 > 预警，按使用率降序
            status_order = {'超期': 0, '预警': 1, '-': 2, '正常': 3, None: 3}
            abnormal_rollers.sort(key=lambda x: (
                min(status_order.get(x['roll_status'], 3), status_order.get(x['motor_status'], 3)),
                -(x.get('roll_ratio') or 0),
            ))

            return {
                'replace': replace_data,
                'status': status_data,
                'abnormal_rollers': abnormal_rollers,
            }
        else:
            print("  ⚠ EHM 数据获取失败")
            return None
    except requests.exceptions.ConnectionError:
        print("  ⚠ 无法连接后端服务，跳过 EHM 数据")
        return None
    except Exception as e:
        print(f"  ⚠ EHM 数据获取异常: {e}")
        return None


# ==================== 电流数据采集 ====================
# 接口限制：单测点单次最多 10000 条；实测采样 2 次/秒，
# 2 小时窗口需要 14400 条会被静默截断，因此统一按 60 分钟切片。
SEGMENT_MINUTES = 60
BATCH_SIZE = 20
FETCH_WORKERS = 4
SAMPLE_DAY_COUNT = 6
RESERVOIR_SIZE = 2000
CAP_THRESHOLD = 10000


class SegmentError(Exception):
    pass


class _Acc:
    """单测点电流聚合器：流式累计，避免百万级采样全部驻留内存。"""

    __slots__ = ('total', 'n', 'sum', 'sumsq', 'min', 'max', 'reservoir', 'seen',
                 'n_over', 'transitions', 'last_above', 'ref_b', 'ref_s')

    def __init__(self, ref_b=None, ref_s=None):
        self.total = 0
        self.n = 0
        self.sum = 0.0
        self.sumsq = 0.0
        self.min = float('inf')
        self.max = float('-inf')
        self.reservoir = []
        self.seen = 0
        self.n_over = 0            # 超过 baseline + 3σ 的采样数
        self.transitions = 0       # 2A 阀值双向跨越次数（用于估算启停）
        self.last_above = None
        self.ref_b = ref_b
        self.ref_s = ref_s

    def add(self, value):
        self.total += 1
        above = value > 2.0
        if self.last_above is not None and above != self.last_above:
            self.transitions += 1
        self.last_above = above
        if not above:              # 剔除停机与启动过渡数据
            return
        self.n += 1
        self.sum += value
        self.sumsq += value * value
        if value < self.min:
            self.min = value
        if value > self.max:
            self.max = value
        if self.ref_b and self.ref_s and value > self.ref_b + EXCEED_K * self.ref_s:
            self.n_over += 1
        # 蓄水池抽样，用少量样本估算 P5/P95
        self.seen += 1
        if len(self.reservoir) < RESERVOIR_SIZE:
            self.reservoir.append(value)
        else:
            idx = random.randrange(self.seen)
            if idx < RESERVOIR_SIZE:
                self.reservoir[idx] = value

    def merge(self, other):
        self.total += other.total
        self.n += other.n
        self.sum += other.sum
        self.sumsq += other.sumsq
        self.n_over += other.n_over
        self.transitions += other.transitions
        if self.ref_b is None and other.ref_b:
            self.ref_b, self.ref_s = other.ref_b, other.ref_s
        if other.min < self.min:
            self.min = other.min
        if other.max > self.max:
            self.max = other.max
        for value in other.reservoir:
            self.seen += 1
            if len(self.reservoir) < RESERVOIR_SIZE:
                self.reservoir.append(value)
            else:
                idx = random.randrange(self.seen)
                if idx < RESERVOIR_SIZE:
                    self.reservoir[idx] = value

    def summary(self):
        if self.n < 5:
            return None
        avg = self.sum / self.n
        arr = np.asarray(self.reservoir, dtype=float)
        # P5-P95 分位距替代峰峰值，避免开机/停机拉大范围
        amplitude = float(np.percentile(arr, 95) - np.percentile(arr, 5))
        var = max(self.sumsq / self.n - avg * avg, 0.0)
        base = self.ref_b
        std = self.ref_s or 0.0
        z = (avg - base) / std if (base and std > 0) else None
        return {
            'avg_current': round(avg, 2),
            'amplitude': round(amplitude, 2),
            'std_dev': round(math.sqrt(var), 2),
            'max_current': round(self.max, 2),
            'min_current': round(self.min, 2),
            'sample_count': self.total,
            'working_count': self.n,
            'exceed_rate': round(self.n_over / self.n, 4),
            'run_ratio': round(self.n / self.total, 4) if self.total else 0.0,
            'load_ratio': round(avg / base, 3) if base else None,
            'z_score': round(z, 2) if z is not None else None,
            'starts': int(round(self.transitions / 2.0)),
        }


def _query_segment(attr_ids, dt, minutes=SEGMENT_MINUTES, max_retries=3, refs=None):
    """取一个时间窗的电流数据并就地聚合。
    返回 (acc_map, row_count)。row_count 命中上限说明接口可能已截断。"""
    refs = refs or {}
    start_ms = int(dt.timestamp() * 1000)
    end_ms = int((dt + datetime.timedelta(minutes=minutes)).timestamp() * 1000)
    payload = {
        'map': {str(a): None for a in attr_ids},
        'startTime': str(start_ms), 'endTime': str(end_ms),
    }
    attr_id_set = set(str(a) for a in attr_ids)
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.post(QUERY_API, json=payload, timeout=120)
            if resp.status_code != 200:
                raise SegmentError('HTTP %s' % resp.status_code)
            d = resp.json()
            if str(d.get('code')) != '0':
                raise SegmentError('code=%s' % d.get('code'))
            raw = d.get('data') or []
            if not isinstance(raw, list) or not raw:
                return {}, 0
            accs = {}
            for item in raw:
                if not item.get('time'):
                    continue
                for key, val in item.items():
                    if key == 'time' or key not in attr_id_set:
                        continue
                    if val is None or val == '':
                        continue
                    try:
                        num = float(val)
                    except (TypeError, ValueError):
                        continue
                    acc = accs.get(key)
                    if acc is None:
                        ref_b, ref_s = refs.get(key, (None, None))
                        acc = accs[key] = _Acc(ref_b, ref_s)
                    acc.add(num)
            return accs, len(raw)
        except Exception as e:      # 网络/解析异常统一重试
            last_err = e
            if attempt < max_retries:
                time.sleep(2 * attempt)
    raise SegmentError(str(last_err))


def fetch_current_analysis(year, month, top_rollers=None):
    """采样整月电流并流式聚合。

    采样策略：整月均匀选取 SAMPLE_DAY_COUNT 个采样日，每个采样日覆盖 24 小时，
    按 60 分钟切片（实测 2 次/秒，单窗口 7200 条，低于接口 10000 条上限）。
    统计量边取边算，内存占用与原采样量无关。
    """
    print("  正在获取整月辊道电流数据...")
    max_days = calendar.monthrange(year, month)[1]

    attr_ids = sorted(set(_ATTR_MAP.values()))
    if not attr_ids:
        print("  ⚠ attr_ids 为空！")
        return {}, {}
    name_by_id = {aid: name for name, aid in _ATTR_MAP.items()}
    print(f"  查询 {len(attr_ids)} 个辊道点位（已剔除 ZS 组）")

    refs = {}
    for name, aid in _ATTR_MAP.items():
        info = BASELINES.get(name)
        if info and info['std'] > 0:
            refs[str(aid)] = (info['baseline'], info['std'])
    print(f"  越限判定基准：{len(refs)}/{len(attr_ids)} 个点位具备 baseline+3σ")

    attr_batches = [attr_ids[i:i + BATCH_SIZE] for i in range(0, len(attr_ids), BATCH_SIZE)]
    day_count = max(1, min(SAMPLE_DAY_COUNT, max_days))
    if day_count == 1:
        sample_days = [max_days // 2]
    else:
        sample_days = sorted({int(round(1 + i * (max_days - 1) / (day_count - 1)))
                              for i in range(day_count)})
    seg_count = 24 * 60 // SEGMENT_MINUTES
    total_tasks = len(sample_days) * seg_count * len(attr_batches)
    print(f"  采样 {len(sample_days)} 天（{', '.join(str(d) for d in sample_days)} 日），"
          f"每天 {seg_count} 个 {SEGMENT_MINUTES} 分钟窗口，每窗口 {len(attr_batches)} 批，"
          f"共 {total_tasks} 次请求，并发 {FETCH_WORKERS}")

    tasks = []
    for day in sample_days:
        base = datetime.datetime(year, month, day)
        for seg in range(seg_count):
            dt = base + datetime.timedelta(minutes=seg * SEGMENT_MINUTES)
            for batch in attr_batches:
                tasks.append((dt, batch))

    def _work(task):
        dt, batch = task
        accs, rows = _query_segment(batch, dt, refs=refs)
        return len(batch), accs, rows

    combined = {}
    done = 0
    failed = 0
    truncated = 0
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        futures = [pool.submit(_work, t) for t in tasks]
        for fut in as_completed(futures):
            done += 1
            try:
                points, accs, rows = fut.result()
            except Exception:
                failed += 1
                continue
            # 接口上限是“单测点每次” 10000 条，需按点位数折算后判断
            if points and rows / points >= CAP_THRESHOLD:
                truncated += 1
            for aid, acc in accs.items():
                cur = combined.get(aid)
                if cur is None:
                    combined[aid] = acc
                else:
                    cur.merge(acc)
            if done % 100 == 0 or done == total_tasks:
                print(f"    进度 {done}/{total_tasks}（失败 {failed}）", flush=True)

    ok = done - failed
    print(f"  请求完成：成功 {ok}/{done}，单点位命中 {CAP_THRESHOLD} 条上限 {truncated} 次")
    if failed:
        print(f"  ⚠ {failed} 个窗口请求失败，对应时段数据缺失")
    if truncated:
        print(f"  ⚠ {truncated} 个窗口触发接口上限，建议把 SEGMENT_MINUTES 调小")
    if not combined:
        print("  ⚠ 本月未获取到电流数据")
        return {}, {
            'points': 0, 'days': sample_days, 'attempts': done, 'ok': ok,
            'failed': failed, 'truncated': truncated,
            'samples_total': 0, 'samples_working': 0, 'theoretical': 0,
        }

    analysis = {}
    for aid_str, acc in combined.items():
        stat = acc.summary()
        if not stat:
            continue
        try:
            name = name_by_id.get(int(aid_str), aid_str)
        except ValueError:
            name = aid_str
        analysis[name] = stat
    total_samples = sum(a.total for a in combined.values())
    working_samples = sum(a.n for a in combined.values())
    print(f"  整月聚合 {total_samples} 条采样，覆盖 {len(analysis)} 个辊道")

    meta = {
        'points': len(analysis),
        'target_points': len(attr_ids),
        'days': sample_days,
        'seg_count': seg_count,
        'segment_minutes': SEGMENT_MINUTES,
        'attempts': done,
        'ok': ok,
        'failed': failed,
        'truncated': truncated,
        'samples_total': total_samples,
        'samples_working': working_samples,
        'theoretical': len(sample_days) * seg_count * 7200 * len(attr_ids),
        'baseline_points': len(refs),
    }
    return analysis, meta


# ==================== 报告各章节 ====================
def build_cover(year, month):
    next_month = month + 1 if month < 12 else 1
    next_year = year if month < 12 else year + 1
    return '\n'.join([
        f"# 日照钢铁控股集团有限公司",
        f"## 全流程智能工厂项目",
        f"## 1#ESP层冷辊道 电机电流监测分析报告",
        f"*1#ESP Laminar Cooling Current Monitoring Report*\n",
        f"**{year}年{month:02d}月**\n",
        f"**产线**：1#ESP 层冷辊道（1ESP1/1ESP2/1ESP3，共 {len(_ATTR_MAP)} 台）｜不含 2150 产线\n",
        f"京华日钢（日照）信息技术有限公司",
        f"{next_year}年{next_month:02d}月\n",
        "---\n",
    ])


def _usage_map(ehm_data):
    """EHM 使用率映射：(工段, 序号) -> 使用率(0~1)，取辊道/电机较大者。"""
    out = {}
    status = (ehm_data or {}).get('status') or {}
    for r in status.get('rows') or []:
        try:
            grp = str(r.get('grp') or '')
            seq = int(r.get('seq'))
        except (TypeError, ValueError):
            continue
        ratios = []
        for key in ('roll_ratio', 'motor_ratio'):
            val = r.get(key)
            if val is None:
                continue
            try:
                ratios.append(float(val) / 100.0)
            except (TypeError, ValueError):
                pass
        if ratios:
            out[(grp, seq)] = max(out.get((grp, seq), 0.0), max(ratios))
    return out


def _hi_grade(hi):
    if hi >= 85:
        return 'A（健康）'
    if hi >= 75:
        return 'B（关注）'
    if hi >= 60:
        return 'C（预警）'
    return 'D（重点）'


def compute_health(data, current_data, ehm_data):
    """设备健康指数（0-100）。
    扣分项：越限率30 + 基线偏移25 + 波动系数20 + 报警15 + 寿命余量10，
    单项封顶见附录 A 指标定义；未取到 baseline 时偏移项不计。"""
    if not current_data:
        return []
    alert_cnt = {d['instance_name']: d['cnt'] for d in data.get('device_stats', [])}
    usage = _usage_map(ehm_data)
    rows = []
    for name, v in current_data.items():
        base = BASELINES.get(name, {})
        b = base.get('baseline')
        s = base.get('std') or 0.0
        avg = v.get('avg_current') or 0.0
        amp = v.get('amplitude') or 0.0
        exceed = v.get('exceed_rate') or 0.0
        z = (avg - b) / s if (b and s > 0) else 0.0
        amp_ratio = amp / avg if avg > 0 else 0.0
        cnt = alert_cnt.get(name, 0)
        grp, seq = instance_to_group(name)
        use = usage.get((grp, seq), 0.0)
        penalty = (30 * min(1.0, exceed / 0.03)
                   + 25 * min(1.0, abs(z) / 4.0)
                   + 20 * min(1.0, amp_ratio / 0.60)
                   + 15 * min(1.0, cnt / 5.0)
                   + 10 * min(1.0, max(0.0, use - 0.8) / 0.2))
        hi = max(0.0, 100.0 - penalty)
        rows.append({
            'name': name, 'grp': grp, 'seq': seq,
            'hi': round(hi, 1), 'grade': _hi_grade(hi),
            'avg': avg, 'amp': amp, 'exceed': exceed, 'z': z,
            'alerts': cnt, 'usage': use, 'base': b, 'sigma': s,
        })
    rows.sort(key=lambda r: r['hi'])
    return rows


def build_one_pager(data, comparison, current_data, cur_meta, ehm_data, health, year, month):
    """一页纸摘要：6 个核心数字 + 3 条结论 + 3 项行动。"""
    total = data['total']
    lines = ["## 一页纸摘要\n"]

    hi_avg = sum(h['hi'] for h in health) / len(health) if health else None
    exceed_avg = (sum(v.get('exceed_rate') or 0 for v in current_data.values()) / len(current_data)
                  if current_data else None)
    coverage = None
    if cur_meta and cur_meta.get('theoretical'):
        coverage = cur_meta['samples_total'] / cur_meta['theoretical'] * 100

    overdue = warn = 0
    if ehm_data and ehm_data.get('replace'):
        rd = ehm_data['replace']
        overdue = rd.get('rollOver', 0) + rd.get('motorOver', 0)
        warn = rd.get('rollWarn', 0) + rd.get('motorWarn', 0)
    d_count = len([h for h in health if h['hi'] < 60])

    lines.append("| 指标 | 本月 | 口径 |")
    lines.append("|------|------|------|")
    lines.append(f"| 设备健康指数 | {hi_avg:.1f} | 0-100，≥85 健康 |" if hi_avg is not None
                 else "| 设备健康指数 | — | 本月无电流数据 |")
    comp = f"（环比{comparison['total']}）" if comparison else ''
    lines.append(f"| 报警总数 | {total} 条{comp} | duration≥3s |")
    lines.append(f"| 平均越限率 | {exceed_avg * 100:.2f}% | current>baseline+3σ 占比 |"
                 if exceed_avg is not None else "| 平均越限率 | — | 无 baseline 或无数据 |")
    lines.append(f"| 数据覆盖率 | {coverage:.1f}% | 实收/理论采样 |"
                 if coverage is not None else "| 数据覆盖率 | — | 本月未采集 |")
    lines.append(f"| 超期设备 | {overdue} 台 | 预警 {warn} 台 |")
    lines.append(f"| 重点设备（HI<60） | {d_count} 台 | 需优先处置 |")
    lines.append("")
    lines.append(f"*统计范围：仅 {LINE_NAME} 辊道 {len(_ATTR_MAP)} 台；2150 产线为独立台账、"
                 f"独立检测模型与独立报警表，不在本报告内。*\n")

    # 三条结论
    lines.append("### 核心结论\n")
    concl = []
    if health:
        worst = health[:3]
        if hi_avg >= 85:
            level = '整体健康'
        elif hi_avg >= 75:
            level = '总体可控，存在局部风险'
        else:
            level = '需重点关注'
        names = '、'.join(f"{h['name']}({h['grp']}/{h['seq']})" if h['grp'] else h['name']
                         for h in worst)
        concl.append(f"**设备健康**：全厂平均健康指数 **{hi_avg:.1f}**（{level}），"
                     f"A/B/C/D 分级为 "
                     f"{len([h for h in health if h['hi'] >= 85])}/"
                     f"{len([h for h in health if 75 <= h['hi'] < 85])}/"
                     f"{len([h for h in health if 60 <= h['hi'] < 75])}/"
                     f"{d_count} 台；最弱三台为 {names}。")
    if total >= 5:
        top_type = data['type_stats'][0]
        concl.append(f"**报警**：本月 {total} 条，{top_type['alert_type']}占比 "
                     f"{top_type['cnt'] / max(total, 1) * 100:.1f}%，"
                     f"涉及 {len(data['device_stats'])} 台设备。")
    else:
        concl.append(f"**报警**：本月仅 {total} 条（<5 条，分布统计不具统计意义），"
                     f"以单点事件方式呈现，不作趋势判断。")
    if current_data:
        ex_sorted = sorted(current_data.items(), key=lambda kv: kv[1].get('exceed_rate') or 0,
                           reverse=True)[:3]
        ex_txt = '、'.join(f"{roller_number(n)}号({v.get('exceed_rate', 0) * 100:.2f}%)"
                          for n, v in ex_sorted if (v.get('exceed_rate') or 0) > 0)
        med = float(np.median([v['avg_current'] for v in current_data.values()]))
        concl.append(f"**电流**：平均工作电流中位数 **{med:.2f}A**，越限率最高为 {ex_txt or '无越限'}。")
    for c in concl[:3]:
        lines.append(f"- {c}")
    lines.append("")

    # 三项行动
    lines.append("### 优先行动\n")
    lines.append("| 优先级 | 对象 | 行动 | 依据 |")
    lines.append("|--------|------|------|------|")
    acts = 0
    for h in health[:3]:
        if h['hi'] >= 75:
            break
        label = f"{h['name']}({h['grp']}/{h['seq']})" if h['grp'] else h['name']
        reason = f"HI={h['hi']}，越限率{h['exceed'] * 100:.2f}%，Z={h['z']:.2f}"
        lines.append(f"| 高 | {label} | 现场检查电流异常原因 | {reason} |")
        acts += 1
    if ehm_data and ehm_data.get('abnormal_rollers'):
        overdue_rows = [r for r in ehm_data['abnormal_rollers'] if r.get('motor_status') == '超期']
        overdue_rows.sort(key=lambda r: -(r.get('motor_days') or 0))
        for r in overdue_rows[:2]:
            lines.append(f"| 中 | {r['grp']}/{r['seq']} 电机 | 安排更换 | "
                         f"超期{(r.get('motor_days') or 0):.0f}天 |")
            acts += 1
    if acts == 0:
        lines.append("| - | 全厂 | 保持现有巡检频次 | 本月无高优先级异常 |")
    lines.append("")
    return '\n'.join(lines)


def build_data_quality(cur_meta, data):
    """数据完整性与采集口径说明"""
    lines = ["## 1 数据与采集口径\n"]
    if not cur_meta or not cur_meta.get('attempts'):
        lines.append("本月未执行电流数据采集（--no-current 或采集失败），"
                     "本报告的电流类指标不可用。\n")
        return '\n'.join(lines)

    attempts = cur_meta['attempts']
    ok = cur_meta.get('ok', 0)
    failed = cur_meta.get('failed', 0)
    samples = cur_meta.get('samples_total', 0)
    working = cur_meta.get('samples_working', 0)
    theo = cur_meta.get('theoretical', 0)
    coverage = samples / theo * 100 if theo else 0
    run_ratio = working / samples * 100 if samples else 0
    days = cur_meta.get('days') or []

    lines.append("| 项目 | 数值 | 说明 |")
    lines.append("|------|------|------|")
    lines.append(f"| 采样点位 | {cur_meta.get('points', 0)} / {cur_meta.get('target_points', 0)} | 已剔除 ZS 转速点位 |")
    lines.append(f"| 采样日 | {len(days)} 天（{', '.join(str(d) for d in days)} 日） | 整月均匀取样，每日 24 个窗口 |")
    lines.append(f"| 时间窗口 | {cur_meta.get('segment_minutes', 60)} 分钟/窗 | 低于接口单点 10000 条上限 |")
    lines.append(f"| 请求成功率 | {ok}/{attempts}（{ok / max(attempts, 1) * 100:.1f}%） | 失败 {failed} 个窗口 |")
    lines.append(f"| 接口截断 | {cur_meta.get('truncated', 0)} 次 | 命中单点位 10000 条上限的窗口数 |")
    lines.append(f"| 实收采样 | {samples:,} 条 | 理论 {theo:,} 条 |")
    lines.append(f"| 数据覆盖率 | {coverage:.1f}% | 实收/理论 |")
    lines.append(f"| 有效运行占比 | {run_ratio:.1f}% | 电流 >2.0A 的采样占比 |")
    lines.append(f"| 基准值覆盖 | {cur_meta.get('baseline_points', 0)} 个点位 | 具备 baseline 与 σ，可算越限率 |")
    lines.append("")

    lines.append("**口径说明**")
    lines.append("- 采样频率实测 2 次/秒；单窗口超 10000 条会被接口静默截断，故统一按 60 分钟切片。")
    lines.append("- 电流统计仅纳入 >2.0A 的采样，剔除停机和启停过渡；停机时段不参与卡阻判定。")
    lines.append("- 越限率 = 电流 > 个体基线 + 3σ 的采样数 / 运行采样数；基线由检测引擎 EMA（α=0.7）维护。")
    if coverage < 95:
        lines.append(f"- 本月覆盖率 {coverage:.1f}%，结论以已采时段为准；缺失时段不参与统计。")
    lines.append("- 报警统计口径：`duration >= 3s`，同一设备 5 分钟窗口内去重。")
    lines.append("")
    if data.get('total', 0) < 5:
        lines.append(f"- 本月报警仅 {data['total']} 条，涉及 {len(data.get('device_stats', []))} 台设备，"
                     "占比、班次等分布指标不具统计意义，仅作事件记录。")
        lines.append("")
    return '\n'.join(lines)


def build_health_section(health, current_data):
    """设备健康总览：分级分布 + 重点关注清单"""
    lines = ["## 2 设备健康总览\n"]
    if not health:
        lines.append("本月未采集电流数据，健康评分不可用。\n")
        return '\n'.join(lines)

    hi_avg = sum(h['hi'] for h in health) / len(health)
    lines.append(f"全厂平均健康指数 **{hi_avg:.1f}**（A≥85，B 75~85，C 60~75，D<60）。"
                 "评分由越限率、基线偏移、波动系数、报警频次、寿命余量五项扣分构成，"
                 "权重与封顶见附录 A。\n")

    grades = ['A（健康）', 'B（关注）', 'C（预警）', 'D（重点）']
    lines.append("### 健康分级分布\n")
    lines.append("| 分级 | 台数 | 占比 | 处置建议 |")
    lines.append("|------|------|------|----------|")
    advice = {'A（健康）': '常规巡检', 'B（关注）': '纳入观察名单',
              'C（预警）': '本月安排点检', 'D（重点）': '优先停机检查/更换'}
    for g in grades:
        n = len([h for h in health if h['grade'] == g])
        lines.append(f"| {g} | {n} | {n / len(health) * 100:.1f}% | {advice[g]} |")
    lines.append("")

    lines.append("### 重点关注设备（健康指数最低 10 台）\n")
    lines.append("| 排名 | 设备(工段/序号) | 健康指数 | 分级 | 均流(A) | 基线(A) | 离散度Z | 越限率 | 报警次数 | 寿命使用率 |")
    lines.append("|------|----------------|---------|------|--------|--------|--------|-------|---------|-----------|")
    for i, h in enumerate(health[:10], 1):
        label = f"{h['name']}({h['grp']}/{h['seq']})" if h['grp'] else h['name']
        base = f"{h['base']:.2f}" if h['base'] else '-'
        use = f"{h['usage'] * 100:.0f}%" if h['usage'] else '-'
        lines.append(f"| {i} | {label} | {h['hi']} | {h['grade']} | {h['avg']:.2f} | {base} | "
                     f"{h['z']:.2f} | {h['exceed'] * 100:.2f}% | {h['alerts']} | {use} |")
    lines.append("")
    lines.append("*Z =（本月均流 - 个体基线）/ 基线σ，|Z|>2 表示本月负载明显偏离历史稳态。*\n")
    return '\n'.join(lines)


def build_kpi_section(current_data, cur_meta):
    """关键运行指标（KPI）"""
    lines = ["## 3 关键运行指标\n"]
    if not current_data:
        lines.append("本月未采集电流数据，KPI 不可用。\n")
        return '\n'.join(lines)

    vals = list(current_data.values())
    avgs = [v['avg_current'] for v in vals]
    amps = [v['amplitude'] for v in vals]
    exc = [v.get('exceed_rate') or 0 for v in vals]
    run = [v.get('run_ratio') or 0 for v in vals]
    loads = [v['load_ratio'] for v in vals if v.get('load_ratio')]
    starts = [v.get('starts') or 0 for v in vals]

    lines.append("| 指标 | 本月 | 口径 |")
    lines.append("|------|------|------|")
    lines.append(f"| 运行电流均值（中位数） | {np.median(avgs):.2f} A | 仅 >2.0A 采样 |")
    lines.append(f"| 电流波动 P5-P95（中位数） | {np.median(amps):.2f} A | 剔除停机与启停过渡 |")
    lines.append(f"| 负载率（中位数） | {np.median(loads):.2f} | 均流/个体基线 |" if loads
                 else "| 负载率（中位数） | — | 无 baseline |")
    lines.append(f"| 越限率（均值/最大） | {np.mean(exc) * 100:.2f}% / {max(exc) * 100:.2f}% | current>baseline+3σ |")
    lines.append(f"| 运行时长占比（中位数） | {np.median(run) * 100:.1f}% | 电流 >2.0A |")
    lines.append(f"| 启停次数（中位数/最大） | {int(np.median(starts))} / {int(max(starts))} | 2A 阀值双向跨越/2 |")
    lines.append("")

    # 工段汇总
    groups = {}
    for name, v in current_data.items():
        grp, _ = instance_to_group(name)
        if not grp:
            continue
        g = groups.setdefault(grp, {'n': 0, 'avg': [], 'exc': [], 'amp': []})
        g['n'] += 1
        g['avg'].append(v['avg_current'])
        g['exc'].append(v.get('exceed_rate') or 0)
        g['amp'].append(v['amplitude'])
    if groups:
        lines.append("### 工段运行对比\n")
        lines.append("| 工段 | 点位数 | 均流中位(A) | 波动中位(A) | 越限率均值 |")
        lines.append("|------|--------|------------|------------|-----------|")
        for grp in sorted(groups):
            g = groups[grp]
            lines.append(f"| {grp} | {g['n']} | {np.median(g['avg']):.2f} | "
                         f"{np.median(g['amp']):.2f} | {np.mean(g['exc']) * 100:.2f}% |")
        lines.append("")

    # 越限率TOP20
    ex_sorted = sorted(current_data.items(), key=lambda kv: kv[1].get('exceed_rate') or 0, reverse=True)
    ex_sorted = [(n, v) for n, v in ex_sorted if (v.get('exceed_rate') or 0) > 0][:15]
    if ex_sorted:
        lines.append("### 越限率 TOP15（超出个体基线 3σ 的时间占比）\n")
        lines.append("| 序号 | 辊道(工段/序号) | 越限率 | 均流(A) | 基线(A) | 最大电流(A) | 启停次数 |")
        lines.append("|------|----------------|-------|--------|--------|------------|---------|")
        for i, (name, v) in enumerate(ex_sorted, 1):
            grp, seq = instance_to_group(name)
            label = f"{roller_number(name)}({grp}/{seq})" if grp else str(roller_number(name))
            base = BASELINES.get(name, {}).get('baseline')
            lines.append(f"| {i} | {label} | {v['exceed_rate'] * 100:.2f}% | {v['avg_current']:.2f} | "
                         f"{base:.2f} | {v['max_current']:.2f} | {v.get('starts', 0)} |" if base else
                         f"| {i} | {label} | {v['exceed_rate'] * 100:.2f}% | {v['avg_current']:.2f} | - | "
                         f"{v['max_current']:.2f} | - |")
        lines.append("")
    else:
        lines.append("本月无辊道触发越限（baseline+3σ），电流状态整体平稳。\n")
    return '\n'.join(lines)


def build_disclaimers():
    return '\n'.join([
        "## 注意事项\n",
        "**一、准确性声明**",
        "本监测分析报告基于技术团队对层冷辊道电机电流的监测和分析所得，报告中所涉及的诊断结果、建议措施等相关信息，均力求客观、准确。但受限于现有技术水平、设备状态、监测环境等因素，本报告可能无法涵盖所有潜在问题或故障。\n",
        "**二、完整性声明**",
        "本监测分析报告涵盖了在现有硬件基础上，设备故障监测时的信息和发现，但鉴于设备的复杂性以及可能的隐藏性故障，报告内容并非绝对完整。使用本报告时，应结合实际情况进行综合判断。\n",
        "**三、免责条款**",
        "本报告的数据真实性、完整性负责，但不对因使用本报告而产生的任何直接或间接损失承担责任。\n",
        "**四、知识产权声明**",
        "本报告中的文字、图表、数据等信息均受知识产权法保护，未经书面许可，不得以任何形式进行复制、传播、修改或使用。\n",
        "---\n",
    ])


def build_fault_scope():
    return '\n'.join([
        "### 监测范围\n",
        "层冷辊道电机电流运行状态数据的及时、有效采集，受网络通畅、数据传输时间、以及工艺参数未接入的制约。目前可监测故障范围如下：\n",
        "- **辊道标高**：标高过高、标高过低",
        "- **辊道跳闸**：电流异常归零",
        "- **辊道卡阻**：非瞬时卡阻故障",
        "- **辊道偏心**",
        "- **辊道晃动**\n",
        "---\n",
    ])


def get_alert_level(alert_type, duration=None):
    """报警分级矩阵：类型 × 持续时长（定义见附录 A）。"""
    dur = float(duration or 0)
    if '严重' in alert_type:
        return '一级'
    if '跳闸' in alert_type:
        return '二级' if dur >= 60 else '三级'
    if '卡阻' in alert_type:
        return '二级' if dur >= 30 else '三级'
    if '预警' in alert_type or '趋势' in alert_type:
        return '四级'
    return '四级'


def _auto_reason(alert_type, duration):
    if '严重跳闸' in alert_type:
        return f'电流长时间归零（{duration}秒），疑似电机故障或供电中断'
    elif '跳闸' in alert_type:
        if duration >= 60:
            return f'电流归零持续{duration}秒，疑似过载保护动作或电气故障'
        return f'电流短暂归零{duration}秒，可能为瞬时过载或手自动切换'
    elif '卡阻' in alert_type:
        if duration >= 30:
            return f'电流持续偏高{duration}秒，疑似机械卡阻或侧导板干涉'
        return f'电流短暂偏高{duration}秒，可能为异物干扰或负载突变'
    elif '趋势' in alert_type or '预警' in alert_type:
        return '电流呈持续升高趋势，需关注设备磨损或标高变化'
    return '电流异常'

def build_stats_section(data, year, month, comparison=None):
    total = data['total']
    avg_dur = sum(a['duration'] for a in data['alerts']) / max(total, 1)
    total_dur = sum(a['duration'] for a in data['alerts'])
    device_count = len(data['device_stats'])
    lines = [
        "## 4 报警与异常分析\n",
        f"### 数据概览\n",
        f"- **报告月份**：{year}年{month}月",
        f"- **报警总数**：{total} 条（涉及 {device_count} 台设备）",
        f"- **已确认**：{data['confirmed']} 条，**未确认**：{data['unconfirmed']} 条",
        f"- **平均持续时间**：{avg_dur:.1f} 秒，**累计故障时长**：{total_dur:.0f} 秒",
    ]
    # 环比对比
    if comparison:
        lines.append(f"- **环比上月**：报警总数 {comparison['total']}（上月 {comparison['total_prev']} 条）")
        avg_prev = comparison['avg_dur_prev']
        if avg_prev > 0:
            dur_chg = (avg_dur - avg_prev) / avg_prev * 100
            lines.append(f"- **平均持续环比**：{'↑' if dur_chg > 0 else '↓'}{abs(dur_chg):.1f}%（上月 {avg_prev:.1f} 秒）")
    lines.append("")
    if total < 5:
        lines.append(f"> 本月报警仅 {total} 条，类型占比、设备排名等分布指标不具统计意义，以下表格仅作事件清单使用。\n")
    lines += [
        "### 报警类型分布\n",
        "| 报警类型 | 次数 | 占比 | 平均持续(秒) | 最大持续(秒) | 总持续(秒) |",
        "|---------|------|------|-------------|-------------|-----------|",
    ]
    for t in data['type_stats']:
        pct = t['cnt'] / max(total, 1) * 100
        lines.append(f"| {t['alert_type']} | {t['cnt']} | {pct:.1f}% | "
                     f"{float(t['avg_dur'] or 0):.1f} | {float(t['max_dur'] or 0):.1f} | {float(t['total_dur'] or 0):.1f} |")
    lines.append("")

    lines += [
        "### 报警设备排名\n",
        "| 排名 | 设备(工段/序号) | 总次数 | 跳闸 | 卡阻 | 预警 | 平均持续(秒) | 最大持续(秒) |",
        "|------|----------------|--------|------|------|------|-------------|-------------|",
    ]
    for i, d in enumerate(data['device_stats'][:10], 1):
        grp, seq = instance_to_group(d['instance_name'])
        name = f"{d['instance_name']}({grp}/{seq})" if grp else d['instance_name']
        lines.append(f"| {i} | {name} | {d['cnt']} | {d['trip_cnt']} | {d['block_cnt']} | "
                     f"{d['trend_cnt']} | {float(d['avg_dur'] or 0):.1f} | {float(d['max_dur'] or 0):.1f} |")
    lines.append("")

    # 工段维度分析
    group_stats = {}
    for d in data['device_stats']:
        grp, _ = instance_to_group(d['instance_name'])
        if grp:
            if grp not in group_stats:
                group_stats[grp] = {'cnt': 0, 'trip': 0, 'block': 0, 'trend': 0, 'devices': 0}
            group_stats[grp]['cnt'] += d['cnt']
            group_stats[grp]['trip'] += d['trip_cnt']
            group_stats[grp]['block'] += d['block_cnt']
            group_stats[grp]['trend'] += d['trend_cnt']
            group_stats[grp]['devices'] += 1
    if group_stats:
        lines += [
            "### 工段报警分布\n",
            "| 工段 | 设备数 | 报警总次数 | 跳闸 | 卡阻 | 预警 |",
            "|------|--------|-----------|------|------|------|",
        ]
        for grp in sorted(group_stats.keys()):
            g = group_stats[grp]
            lines.append(f"| {grp} | {g['devices']} | {g['cnt']} | {g['trip']} | {g['block']} | {g['trend']} |")
        lines.append("")
    return '\n'.join(lines)


def build_alert_detail_table(data, current_data=None):
    """报警明细：等级矩阵 + 峰值与个体基线的对比，保证可追溯。"""
    lines = ["## 5 报警明细与闭环\n"]
    if not data['alerts']:
        lines.append("本月无报警记录。\n")
        return '\n'.join(lines)

    total = data['total']
    confirmed = data.get('confirmed', 0)
    rate = confirmed / total * 100 if total else 0
    lines.append(f"本月共 {total} 条报警，已确认 **{confirmed}** 条（闭环率 {rate:.0f}%）。")
    if confirmed == 0 and total:
        lines.append("*审核建议：报警尚未确认，未形成“发现-确认-处理-验证”闭环，"
                     "建议在系统内完成确认并填写处理措施。*")
    lines.append("")

    lines.append("### 报警明细\n")
    lines.append("| 序号 | 设备(工段/序号) | 等级 | 开始时间 | 持续(秒) | 类型 | 峰值(A) | 基线(A) | 倍率 | 判定依据 |")
    lines.append("|------|----------------|------|---------|---------|------|--------|--------|------|---------|")
    for i, a in enumerate(data['alerts'], 1):
        name = a['instance_name']
        grp, seq = instance_to_group(name)
        label = f"{name}({grp}/{seq})" if grp else name
        dur = int(a.get('duration') or 0)
        level = get_alert_level(a['alert_type'], dur)
        start = a['start_time'].strftime('%m-%d %H:%M') if a['start_time'] else ''
        desc = (a.get('description') or '').strip()
        peak = None
        m = re.search(r'电流[大于超过]\s*([0-9.]+)\s*A', desc)
        if m:
            peak = float(m.group(1))
        base = BASELINES.get(name, {}).get('baseline')
        peak_txt = f"{peak:.1f}" if peak else '-'
        base_txt = f"{base:.2f}" if base else '-'
        ratio_txt = f"{peak / base:.2f}x" if (peak and base) else '-'
        if peak and base:
            evidence = f"峰值{peak:.1f}A，为基线{base:.2f}A 的{peak / base:.1f} 倍"
        elif desc:
            evidence = desc.replace('|', '/').replace('\n', ' ')[:40]
        else:
            evidence = _auto_reason(a['alert_type'], dur)
        lines.append(f"| {i} | {label} | {level} | {start} | {dur} | {a['alert_type']} | "
                     f"{peak_txt} | {base_txt} | {ratio_txt} | {evidence} |")
    lines.append("")
    return '\n'.join(lines)


def build_time_distribution(data):
    """时段分布 + 重复报警识别（样本量 <5 时仅列事件，不推导规律）"""
    lines = []
    total = data.get('total', 0)
    alerts = data.get('alerts', [])
    if total < 5:
        if not alerts:
            return ''
        lines.append("## 6 报警时间分布\n")
        lines.append(f"本月报警 {total} 条（<5 条），样本量不足，仅列发生时刻，"
                     "不作时段/班次规律分析。\n")
        lines.append("| 设备 | 时间 | 类型 | 持续(秒) |")
        lines.append("|------|------|------|---------|")
        for a in alerts:
            grp, seq = instance_to_group(a['instance_name'])
            label = f"{a['instance_name']}({grp}/{seq})" if grp else a['instance_name']
            when = a['start_time'].strftime('%m-%d %H:%M') if a['start_time'] else ''
            lines.append(f"| {label} | {when} | {a['alert_type']} | {int(a.get('duration') or 0)} |")
        lines.append("")
        return '\n'.join(lines)

    # 日分布分析
    daily = data.get('daily_stats', [])
    if daily and len(daily) > 1:
        lines.append("## 6 报警时间分布\n")
        lines.append("### 日期分布\n")
        peak_day = max(daily, key=lambda x: x['cnt'])
        avg_daily = sum(d['cnt'] for d in daily) / len(daily)
        lines.append(f"报警分布在 **{len(daily)}** 天，日均 **{avg_daily:.1f}** 次。"
                     f"报警最多的一天为 **{peak_day['day'].strftime('%m-%d')}**（{peak_day['cnt']}次）。")
        # 标注密集日（超过日均 2 倍）
        heavy_days = [d for d in daily if d['cnt'] > avg_daily * 2 and d['cnt'] >= 3]
        if heavy_days:
            day_strs = ', '.join(d['day'].strftime('%m-%d') for d in heavy_days)
            lines.append(f"报警密集日：{day_strs}，建议关联当日生产工况排查。")
        lines.append("")

    # 小时分布分析
    hourly = data.get('hourly_stats', [])
    if hourly and len(hourly) > 1:
        lines.append("### 时段分布\n")
        peak_hr = max(hourly, key=lambda x: x['cnt'])
        # 分三班：早班(8-16)、中班(16-0)、夜班(0-8)
        shift_cnt = {'早班(08-16)': 0, '中班(16-00)': 0, '夜班(00-08)': 0}
        for h in hourly:
            hr = int(h['hr'])
            if 8 <= hr < 16:
                shift_cnt['早班(08-16)'] += h['cnt']
            elif 16 <= hr < 24:
                shift_cnt['中班(16-00)'] += h['cnt']
            else:
                shift_cnt['夜班(00-08)'] += h['cnt']
        lines.append("报警最多时段为 **{}:00**，班组分布：".format(f"{int(peak_hr['hr']):02d}"))
        lines.append("| 班组 | 报警次数 |")
        lines.append("|------|---------|")
        for shift, cnt in shift_cnt.items():
            lines.append(f"| {shift} | {cnt} |")
        lines.append("")

    # 重复报警识别
    alerts = data.get('alerts', [])
    repeat_groups = {}
    for a in alerts:
        name = a['instance_name']
        if name not in repeat_groups:
            repeat_groups[name] = []
        repeat_groups[name].append(a)
    repeat_devices = {k: v for k, v in repeat_groups.items() if len(v) >= 3}
    if repeat_devices:
        lines.append("### 重复报警设备（≥3次）\n")
        lines.append("以下设备本月报警频繁，建议重点排查根因：\n")
        lines.append("| 设备 | 报警次数 | 主要类型 | 最近一次 |")
        lines.append("|------|---------|---------|---------|")
        for name, als in sorted(repeat_devices.items(), key=lambda x: -len(x[1])):
            grp, seq = instance_to_group(name)
            label = f"{name}({grp}/{seq})" if grp else name
            main_type = max(set(a['alert_type'] for a in als), key=lambda t: sum(1 for a in als if a['alert_type'] == t))
            last_time = max(a['start_time'] for a in als).strftime('%m-%d %H:%M')
            lines.append(f"| {label} | {len(als)} | {main_type} | {last_time} |")
        lines.append("")

    if lines:
        return '\n'.join(lines)
    return ''


def build_action_items(data, ehm_data, health=None):
    """下月行动计划"""
    lines = ["## 10 下月行动计划\n"]
    items = []

    # 基于EHM超期设备
    if ehm_data and ehm_data.get('abnormal_rollers'):
        overdue = [r for r in ehm_data['abnormal_rollers'] if r.get('motor_status') == '超期']
        # 按超期天数降序
        overdue.sort(key=lambda r: -(r.get('motor_days') or 0))
        for r in overdue[:5]:
            grp_seq = f"{r['grp']}/{r['seq']}"
            days = r.get('motor_days', 0)
            items.append(('高', grp_seq, '安排更换', f'电机超期{days:.0f}天'))

    # 基于报警高频设备
    for d in data.get('device_stats', [])[:3]:
        if d['cnt'] >= 3:
            grp, seq = instance_to_group(d['instance_name'])
            label = f"{d['instance_name']}({grp}/{seq})" if grp else d['instance_name']
            main_type = '卡阻' if d['block_cnt'] > d['trip_cnt'] else '跳闸' if d['trip_cnt'] > 0 else '预警'
            items.append(('中', label, '现场检查', f'本月{main_type}报警{d["cnt"]}次'))

    # 基于预警设备
    if ehm_data and ehm_data.get('abnormal_rollers'):
        warning = [r for r in ehm_data['abnormal_rollers'] if r.get('motor_status') == '预警' and (r.get('motor_ratio') or 0) >= 90]
        for r in warning[:3]:
            grp_seq = f"{r['grp']}/{r['seq']}"
            items.append(('中', grp_seq, '列入更换计划', f'电机使用率{r.get("motor_ratio")}%，预计下月超期'))

    if items:
        lines.append("| 优先级 | 设备 | 行动 | 原因 |")
        lines.append("|--------|------|------|------|")
        for priority, device, action, reason in items:
            lines.append(f"| {priority} | {device} | {action} | {reason} |")
    else:
        lines.append("本月设备运行状态良好，暂无紧急行动项。")
    lines.append("")
    return '\n'.join(lines)


def build_replacement_section(data, year, month, ehm_data=None):
    lines = ["## 8 设备更换与寿命状态\n"]

    if ehm_data and ehm_data.get('replace'):
        rd = ehm_data['replace']
        # 当月更换统计
        roll_replaced = rd.get('rollReplacedMonth', 0)
        motor_replaced = rd.get('motorReplacedMonth', 0)
        roll_warn = rd.get('rollWarn', 0)
        roll_over = rd.get('rollOver', 0)
        motor_warn = rd.get('motorWarn', 0)
        motor_over = rd.get('motorOver', 0)
        total_replaced = roll_replaced + motor_replaced
        total_warn_over = roll_warn + roll_over + motor_warn + motor_over

        lines.append(f"### 本月更换统计\n")
        lines.append(f"本月共更换设备 **{total_replaced}** 台（辊道 {roll_replaced} 台，电机 {motor_replaced} 台）。\n")
        lines.append(f"当前预警设备 **{roll_warn + motor_warn}** 台，超期设备 **{roll_over + motor_over}** 台。\n")

        # 获取生命周期基准
        meta = (ehm_data.get('status') or {}).get('meta', {})
        roll_cycle = int(meta.get('roll_cycle', 1637))
        motor_cycle = int(meta.get('motor_cycle', 730))

        # 异常设备明细（仅当月关注的预警/超期）
        abnormal = ehm_data.get('abnormal_rollers', [])
        if abnormal:
            lines.append(f"### 预警/超期设备明细（共 {len(abnormal)} 台）\n")
            lines.append(f"*辊道正常使用周期: {roll_cycle}天, 电机正常使用周期: {motor_cycle}天*\n")
            lines.append("| 工段/辊道 | 电机状态 | 电机使用率 | 已用天数 | 标准周期 | 剩余/超期 |")
            lines.append("|-----------|---------|-----------|---------|---------|----------|")
            for r in abnormal[:30]:
                grp_seq = f"{r['grp']}/{r['seq']}"
                motor_s = r.get('motor_status', '-')
                if motor_s not in ('预警', '超期'):
                    motor_s = '-'
                motor_r = f"{r['motor_ratio']}%" if r.get('motor_ratio') is not None else '-'
                motor_d = f"{r['motor_days']:.1f}" if r.get('motor_days') is not None else '-'
                # 计算剩余/超期天数
                if r.get('motor_ratio') is not None:
                    remaining = motor_cycle - (r.get('motor_days') or 0)
                    remaining = round(remaining, 1)
                    if remaining >= 0:
                        remain_str = f"剩{remaining}天"
                    else:
                        remain_str = f"超期{-remaining}天"
                else:
                    remain_str = '-'
                lines.append(f"| {grp_seq} | {motor_s} | {motor_r} | {motor_d} | {motor_cycle}天 | {remain_str} |")
            lines.append("")
        else:
            lines.append("当前无预警或超期设备。\n")
    else:
        # 降级：基于报警数据推断
        lines.append("*（EHM 数据暂不可用，以下基于报警频次推断）*\n")
        near_due = [d for d in data.get('device_stats', []) if d['cnt'] >= 3]
        if near_due:
            lines.append(f"以下 {len(near_due)} 台设备本月报警频繁（≥3次），建议列入更换或重点检修计划：\n")
            lines.append("| 设备 | 报警次数 | 主要类型 | 建议 |")
            lines.append("|------|---------|---------|------|")
            for d in near_due:
                num = roller_number(d['instance_name'])
                main_type = '卡阻' if d['block_cnt'] > d['trip_cnt'] else '跳闸' if d['trip_cnt'] > 0 else '预警'
                lines.append(f"| {num}号 | {d['cnt']} | {main_type} | 现场检查并评估更换 |")
        else:
            lines.append("本月无频繁报警设备，暂无更换建议。")
    lines.append("")
    return '\n'.join(lines)


def build_current_analysis_section(current_data):
    lines = ["## 7 电流状态分析\n"]
    if not current_data:
        lines.append("本月未获取到足够的电流数据进行分析。\n")
        return '\n'.join(lines)

    # 电流波动分析
    lines.append("### 电流波动分析\n")
    lines.append("电流波动幅度反映辊道运行平稳性，波动越大说明机械或电气问题越突出。以下基于采样时段内各辊道电流P5-P95分位距计算（排除停机过渡）。\n")

    amp_sorted = sorted(current_data.items(), key=lambda x: x[1]['amplitude'], reverse=True)
    if amp_sorted:
        amps = [v['amplitude'] for _, v in amp_sorted]
        q1, q3 = np.percentile(amps, 25), np.percentile(amps, 75)
        iqr = q3 - q1
        upper = q3 + 1.5 * iqr
        med = float(np.median(amps))
        lines.append(f"全部辊道电流波动中位数为 **{med:.2f}A**，正常波动上界（IQR×1.5）为 **{upper:.2f}A**。")
        outliers = [name for name, v in amp_sorted if v['amplitude'] > upper]
        if outliers:
            lines.append(f"以下辊道波动超出正常范围：{', '.join(str(roller_number(n)) + '号' for n in outliers)}，建议关注。\n")
        else:
            lines.append("所有辊道电流波动均在正常范围内。\n")

    lines.append("**电流波动 TOP5**：\n")
    lines.append("| 序号 | 辊道号 | 波动幅度P5-P95(A) | 标准差(A) | 平均电流(A) |")
    lines.append("|------|--------|---------------|-----------|-------------|")
    for i, (name, v) in enumerate(amp_sorted[:5], 1):
        lines.append(f"| {i} | {roller_number(name)} | {v['amplitude']:.2f} | {v.get('std_dev', 0):.2f} | {v['avg_current']:.2f} |")
    lines.append("")

    # 工作电流分布
    lines.append("### 工作电流分布（标高参考）\n")
    lines.append("平均工作电流可间接反映辊道标高状态，电流偏高通常意味着标高偏高或负载偏大。\n")
    height_sorted = sorted(current_data.items(), key=lambda x: x[1]['avg_current'], reverse=True)
    if height_sorted:
        currents = [v['avg_current'] for _, v in height_sorted]
        q1, q3 = np.percentile(currents, 25), np.percentile(currents, 75)
        iqr = q3 - q1
        upper = q3 + 1.5 * iqr
        med = float(np.median(currents))
        lines.append(f"全部辊道平均工作电流中位数为 **{med:.2f}A**，分布范围为 {min(currents):.2f}A ~ {max(currents):.2f}A。")
        outliers_h = [(name, v) for name, v in height_sorted if v['avg_current'] > upper]
        if outliers_h:
            nums = ', '.join(f"{roller_number(n)}号" for n, _ in outliers_h)
            lines.append(f"以下辊道平均电流偏高（超过 {upper:.2f}A），建议点检时关注标高：{nums}。\n")
        else:
            lines.append("所有辊道平均工作电流分布均匀，无明显异常。\n")

    lines.append("**平均电流 TOP5**：\n")
    lines.append("| 序号 | 辊道号 | 平均电流(A) | 波动幅度(A) |")
    lines.append("|------|--------|------------|------------|")
    for i, (name, v) in enumerate(height_sorted[:5], 1):
        lines.append(f"| {i} | {roller_number(name)} | {v['avg_current']:.2f} | {v['amplitude']:.2f} |")
    lines.append("")

    return '\n'.join(lines)


# ==================== AI 分段生成 ====================
def build_data_summary(data, current_data, ehm_data, year, month):
    """按维度构建各段 AI 分析所需的数据摘要"""
    total = data['total']
    avg_dur = sum(a['duration'] for a in data['alerts']) / max(total, 1)
    total_dur = sum(a['duration'] for a in data['alerts'])
    device_count = len(data['device_stats'])

    alert_info = f"{year}年{month}月报警总数{total}条，涉及{device_count}台设备，"
    alert_info += f"已确认{data['confirmed']}条，未确认{data['unconfirmed']}条，"
    alert_info += f"平均持续{avg_dur:.1f}秒，累计故障{total_dur:.0f}秒。\n"
    alert_info += "类型分布：\n"
    for t in data['type_stats']:
        pct = t['cnt'] / max(total, 1) * 100
        alert_info += f"  {t['alert_type']}: {t['cnt']}次({pct:.1f}%), 平均持续{float(t['avg_dur'] or 0):.1f}秒, 最大{float(t['max_dur'] or 0):.1f}秒\n"

    device_info = "设备排名TOP10：\n"
    for i, d in enumerate(data['device_stats'][:10], 1):
        grp, seq = instance_to_group(d['instance_name'])
        name = f"{d['instance_name']}({grp}/{seq})" if grp else d['instance_name']
        device_info += f"  {i}. {name}: 共{d['cnt']}次(跳闸{d['trip_cnt']}/卡阻{d['block_cnt']}/预警{d['trend_cnt']}), "
        device_info += f"平均持续{float(d['avg_dur'] or 0):.1f}秒, 最大{float(d['max_dur'] or 0):.1f}秒\n"

    current_info = ""
    if current_data:
        amp_sorted = sorted(current_data.items(), key=lambda x: x[1]['amplitude'], reverse=True)
        amps = [v['amplitude'] for _, v in amp_sorted]
        med = float(np.median(amps)) if amps else 0
        current_info = f"整月电流波动中位数{med:.2f}A，采样{sum(v['sample_count'] for v in current_data.values())}条。\n"
        current_info += "波动TOP10：\n"
        for i, (n, v) in enumerate(amp_sorted[:10], 1):
            current_info += f"  {i}. 辊道{roller_number(n)}: 波动={v['amplitude']}A, 均流={v['avg_current']}A, "
            current_info += f"最大={v['max_current']}A, 最小={v['min_current']}A\n"
        height_sorted = sorted(current_data.items(), key=lambda x: x[1]['avg_current'], reverse=True)
        currents = [v['avg_current'] for _, v in height_sorted]
        if currents:
            current_info += f"\n平均电流范围: {min(currents):.2f}A ~ {max(currents):.2f}A, 中位数{float(np.median(currents)):.2f}A\n"
        current_info += "均流TOP10：\n"
        for i, (n, v) in enumerate(height_sorted[:10], 1):
            current_info += f"  {i}. 辊道{roller_number(n)}: 均流={v['avg_current']}A, 波动={v['amplitude']}A\n"

    ehm_info = ""
    if ehm_data and ehm_data.get('replace'):
        rd = ehm_data['replace']
        ehm_info = f"本月更换: 辊道{rd.get('rollReplacedMonth',0)}台, 电机{rd.get('motorReplacedMonth',0)}台\n"
        ehm_info += f"当前预警: 辊道{rd.get('rollWarn',0)}台, 电机{rd.get('motorWarn',0)}台\n"
        ehm_info += f"当前超期: 辊道{rd.get('rollOver',0)}台, 电机{rd.get('motorOver',0)}台\n"
        abnormal = ehm_data.get('abnormal_rollers', [])
        overdue = [r for r in abnormal if r.get('motor_status') == '超期']
        if overdue:
            ehm_info += "超期电机TOP5: "
            for r in overdue[:5]:
                ehm_info += f"{r['grp']}/{r['seq']}(使用率{r.get('motor_ratio')}%, 已用{r.get('motor_days',0):.0f}天) "
            ehm_info += "\n"

    return {
        'alert': alert_info,
        'device': device_info,
        'current': current_info,
        'ehm': ehm_info,
    }


AI_SECTIONS = [
    {
        'title': '报警信息分析',
        'data_keys': ['alert'],
        'prompt_tpl': '根据以下{year}年{month}月报警数据，按以下结构输出分析（200-300字）：\n'
                      '1. 总体判断（一句话结论）\n'
                      '2. 关键发现（2-3个要点）\n'
                      '3. 风险提示（最需要关注的问题）\n'
                      '直接输出内容，不要标题编号。',
    },
    {
        'title': '重点设备诊断',
        'data_keys': ['device'],
        'prompt_tpl': '根据以下{year}年{month}月设备报警数据，按以下结构输出分析（200-300字）：\n'
                      '1. 故障最多设备及其故障模式\n'
                      '2. 风险评估（高/中/低）\n'
                      '3. 建议措施\n'
                      '直接输出内容，不要标题编号。',
    },
    {
        'title': '电流趋势分析',
        'data_keys': ['current'],
        'prompt_tpl': '根据以下{year}年{month}月电流采样数据，按以下结构输出分析（200-300字）：\n'
                      '1. 电流波动总体情况\n'
                      '2. 异常辊道识别（波动偏大或均流偏高）\n'
                      '3. 建议关注点\n'
                      '直接输出内容，不要标题编号。',
    },
    {
        'title': '设备健康与维护建议',
        'data_keys': ['device', 'ehm'],
        'prompt_tpl': '根据以下{year}年{month}月设备状态数据，按以下结构输出分析（200-300字）：\n'
                      '1. 超期/预警设备总体情况\n'
                      '2. 优先更换建议（按超期天数排序）\n'
                      '3. 预防性维护建议\n'
                      '直接输出内容，不要标题编号。',
    },
]


def _split_sections(text):
    """把规则模板分析按 ### 标题拆成 {标题: 正文}，供 AI 分段兜底"""
    result = {}
    for block in re.split(r'\n(?=### )', text or ''):
        block = block.strip()
        if not block.startswith('### '):
            continue
        title, _, body = block[4:].partition('\n')
        result[title.strip()] = body.strip()
    return result


def generate_ai_analysis(data_summary, year, month, model=OLLAMA_MODEL, fallbacks=None):
    """分段生成 AI 分析，每段独立调用 Ollama；输出过短时用规则模板兜底"""
    fallbacks = fallbacks or {}
    print(f"  分 {len(AI_SECTIONS)} 段生成 AI 分析...")
    sections = []
    for i, sec in enumerate(AI_SECTIONS, 1):
        sec_data = '\n'.join(data_summary.get(k, '') for k in sec['data_keys'])
        prompt = sec['prompt_tpl'].format(year=year, month=month)

        print(f"    [{i}/{len(AI_SECTIONS)}] 生成「{sec['title']}」...", end=' ', flush=True)
        result = call_ollama(f"{prompt}\n\n数据：\n{sec_data}", model)

        # 质量闸门：输出过短通常是模型开小差，用精简数据再试一次
        if result and len(result) < 80:
            print(f"过短({len(result)}字)重试...", end=' ', flush=True)
            compact = '\n'.join(ln for ln in sec_data.splitlines() if ln.strip())[:800]
            retry = call_ollama(f"{prompt}\n\n数据：\n{compact}", model)
            if retry and len(retry) > len(result):
                result = retry

        if result and len(result) >= 80:
            sections.append(f"### {sec['title']}\n\n{result}")
            print(f"✅ {len(result)}字符")
        else:
            body = fallbacks.get(sec['title'], '')
            if body:
                print("⚠ AI 未生成，已用规则模板兜底")
            else:
                body = '（本月数据不足，未生成分析）'
                print("⚠ 未生成")
            sections.append(f"### {sec['title']}\n\n{body}")

    return '\n\n'.join(sections)


def generate_rule_based_analysis(data, current_data, ehm_data, year, month):
    """规则模板兜底 AI 分析，确保报告始终有分析内容"""
    total = data['total']
    device_count = len(data['device_stats'])
    sections = []

    # 报警信息分析
    alert_lines = ["### 报警信息分析\n"]
    if total == 0:
        alert_lines.append(f"{year}年{month}月无报警记录，设备运行状态良好。")
    else:
        alert_lines.append(f"本月共报警 **{total}** 条，涉及 **{device_count}** 台设备。")
        for t in data['type_stats']:
            pct = t['cnt'] / max(total, 1) * 100
            alert_lines.append(f"{t['alert_type']}占{pct:.0f}%（{t['cnt']}次），平均持续{float(t['avg_dur'] or 0):.1f}秒。")
        # 时段特征
        hourly = data.get('hourly_stats', [])
        if hourly:
            peak = max(hourly, key=lambda x: x['cnt'])
            alert_lines.append(f"报警多发时段为 **{int(peak['hr']):02d}:00**。")
    sections.append('\n'.join(alert_lines))

    # 重点设备诊断
    device_lines = ["### 重点设备诊断\n"]
    if data['device_stats']:
        top = data['device_stats'][:3]
        for d in top:
            grp, seq = instance_to_group(d['instance_name'])
            label = f"{d['instance_name']}({grp}/{seq})" if grp else d['instance_name']
            main_type = '卡阻' if d['block_cnt'] > d['trip_cnt'] else '跳闸' if d['trip_cnt'] > 0 else '预警'
            risk = '高' if d['cnt'] >= 5 else '中' if d['cnt'] >= 3 else '低'
            device_lines.append(f"**{label}**：{d['cnt']}次报警，主要为{main_type}，风险{risk}。")
        if top[0]['cnt'] >= 5:
            device_lines.append(f"建议对{top[0]['instance_name']}进行现场检查，评估是否需要更换或检修。")
    else:
        device_lines.append("本月无设备报警。")
    sections.append('\n'.join(device_lines))

    # 电流趋势分析
    current_lines = ["### 电流趋势分析\n"]
    if current_data:
        currents = [v['avg_current'] for v in current_data.values()]
        med = float(np.median(currents))
        current_lines.append(f"全部辊道平均工作电流中位数 **{med:.2f}A**。")
        # 异常辊道
        amp_sorted = sorted(current_data.items(), key=lambda x: x[1]['amplitude'], reverse=True)
        if amp_sorted:
            amps = [v['amplitude'] for _, v in amp_sorted]
            q1, q3 = np.percentile(amps, 25), np.percentile(amps, 75)
            upper = q3 + 1.5 * (q3 - q1)
            outliers = [roller_number(n) for n, v in amp_sorted if v['amplitude'] > upper]
            if outliers:
                nums = ', '.join(f"{n}号" for n in outliers[:5])
                current_lines.append(f"波动异常辊道：{nums}，建议关注机械状态。")
            else:
                current_lines.append("所有辊道电流波动在正常范围内。")
    else:
        current_lines.append("本月未获取到足够的电流数据。")
    sections.append('\n'.join(current_lines))

    # 维护建议
    maint_lines = ["### 设备健康与维护建议\n"]
    if ehm_data and ehm_data.get('abnormal_rollers'):
        overdue = [r for r in ehm_data['abnormal_rollers'] if r.get('motor_status') == '超期']
        if overdue:
            maint_lines.append(f"当前 **{len(overdue)}** 台电机超期运行。")
            for r in overdue[:3]:
                days = r.get('motor_days', 0)
                maint_lines.append(f"{r['grp']}/{r['seq']}已超期{days:.0f}天，建议优先安排更换。")
        warning = [r for r in ehm_data['abnormal_rollers'] if r.get('motor_status') == '预警']
        if warning:
            maint_lines.append(f"另有 **{len(warning)}** 台预警设备，建议列入下月更换计划。")
    else:
        maint_lines.append("建议根据报警频次安排常规点检。")
    sections.append('\n'.join(maint_lines))

    return '\n\n'.join(sections)


def generate_charts(data, current_data, year, month, health=None):
    """生成报告图表（matplotlib）。无中文字体时自动改用英文标签。"""
    if not HAS_MATPLOTLIB:
        return {}

    def L(zh, en):
        return zh if CHART_CJK else en

    def type_label(name):
        if CHART_CJK:
            return name
        for cn, en in (('严重跳闸', 'Severe trip'), ('跳闸', 'Trip'), ('卡阻', 'Block'),
                       ('预警', 'Warning'), ('趋势', 'Trend')):
            if cn in (name or ''):
                return en
        return name

    charts = {}
    try:
        # 1. 报警日趋势
        daily = data.get('daily_stats', [])
        if daily:
            fig, ax = plt.subplots(figsize=(8, 3))
            days = [d['day'].strftime('%m-%d') for d in daily]
            cnts = [d['cnt'] for d in daily]
            ax.bar(days, cnts, color='#409eff', alpha=0.7)
            ax.set_title(L(f'{year}年{month}月报警日趋势', f'Daily alerts {year}-{month:02d}'), fontsize=12)
            ax.set_ylabel(L('报警次数', 'Alerts'))
            ax.yaxis.set_major_locator(MaxNLocator(integer=True))
            ax.margins(y=0.12)
            plt.xticks(rotation=45, fontsize=8)
            plt.tight_layout()
            buf = io.BytesIO()
            fig.savefig(buf, format='png', dpi=120)
            plt.close(fig)
            buf.seek(0)
            charts['daily'] = buf

        # 2. 报警类型饼图
        type_stats = data.get('type_stats', [])
        if type_stats:
            fig, ax = plt.subplots(figsize=(5, 4))
            labels = [type_label(t['alert_type']) for t in type_stats]
            sizes = [t['cnt'] for t in type_stats]
            colors = ['#f56c6c', '#e6a23c', '#409eff', '#67c23a', '#909399'][:len(labels)]
            ax.pie(sizes, labels=labels, colors=colors, autopct='%1.1f%%', startangle=90)
            ax.set_title(L('报警类型分布', 'Alert type distribution'), fontsize=12)
            plt.tight_layout()
            buf = io.BytesIO()
            fig.savefig(buf, format='png', dpi=120)
            plt.close(fig)
            buf.seek(0)
            charts['type_pie'] = buf

        # 3. 平均电流分布
        if current_data:
            fig, ax = plt.subplots(figsize=(8, 3.5))
            sorted_by_avg = sorted(current_data.items(), key=lambda x: x[1]['avg_current'])
            names = [L(f'{roller_number(n)}号', f'No.{roller_number(n)}')
                     for n, _ in sorted_by_avg[:20]]
            avgs = [v['avg_current'] for _, v in sorted_by_avg[:20]]
            ax.barh(names, avgs, color='#409eff', alpha=0.7)
            ax.set_title(L('辊道平均电流 TOP20（标高参考）', 'Avg current TOP20 (level reference)'), fontsize=12)
            ax.set_xlabel(L('平均电流 (A)', 'Average current (A)'))
            plt.yticks(fontsize=8)
            plt.tight_layout()
            buf = io.BytesIO()
            fig.savefig(buf, format='png', dpi=120)
            plt.close(fig)
            buf.seek(0)
            charts['current_bar'] = buf

        # 4. 健康指数最低 15 台
        if health:
            fig, ax = plt.subplots(figsize=(8, 4))
            worst = health[:15][::-1]
            labels = [f"{h['name']}({h['grp']}/{h['seq']})" if h['grp'] else h['name'] for h in worst]
            values = [h['hi'] for h in worst]
            colors = ['#c0392b' if v < 60 else '#e67e22' if v < 75
                      else '#f1c40f' if v < 85 else '#27ae60' for v in values]
            ax.barh(labels, values, color=colors)
            ax.set_xlim(0, 100)
            ax.axvline(60, color='#c0392b', linestyle='--', linewidth=0.8)
            ax.axvline(85, color='#27ae60', linestyle='--', linewidth=0.8)
            ax.set_title(L('设备健康指数（最低 15 台）', 'Health index (bottom 15)'), fontsize=12)
            ax.set_xlabel(L('健康指数', 'Health index'))
            plt.yticks(fontsize=7)
            plt.tight_layout()
            buf = io.BytesIO()
            fig.savefig(buf, format='png', dpi=120)
            plt.close(fig)
            buf.seek(0)
            charts['health'] = buf

        print(f"  ✅ 生成了 {len(charts)} 张图表")
    except Exception as e:
        print(f"  ⚠ 图表生成失败: {e}")
    return charts

def call_ollama(prompt, model=OLLAMA_MODEL, max_retries=2, num_predict=700):
    """调用 Ollama 生成 AI 分析。
    关闭思维链、限制输出长度、加重复惩罚，避免 CPU 端长时间复读。"""
    for attempt in range(1, max_retries + 1):
        try:
            payload = {
                'model': model, 'prompt': prompt, 'stream': False,
                'keep_alive': '10m',
                'think': False,
                'options': {
                    'temperature': 0.3,
                    'num_predict': num_predict,
                    'repeat_penalty': 1.12,
                    'stop': ['\n\n\n'],
                },
            }
            resp = requests.post(OLLAMA_URL, json=payload, timeout=OLLAMA_TIMEOUT)
            think_disabled = True
            if resp.status_code == 400 and 'think' in resp.text:
                # 旧版本 Ollama 不认 think 字段，去掉后重试一次
                payload.pop('think', None)
                think_disabled = False
                resp = requests.post(OLLAMA_URL, json=payload, timeout=OLLAMA_TIMEOUT)
            if resp.status_code != 200:
                print(f"  ⚠ Ollama 返回 {resp.status_code}")
                if attempt < max_retries:
                    print(f"    第 {attempt} 次重试...")
                    time.sleep(5)
                    continue
                return None
            result = resp.json()
            response = (result.get('response') or '').strip()
            if not response and result.get('thinking'):
                response = result['thinking']
            if not response:
                return None
            if not think_disabled:
                response = _strip_thinking(response)
            response = _clean_ai_output(response)
            return response if response else None
        except requests.exceptions.ConnectionError:
            print("  ⚠ 无法连接 Ollama，请确认 ollama serve 已运行")
            return None
        except requests.exceptions.Timeout:
            print(f"  ⚠ Ollama 超时 ({OLLAMA_TIMEOUT}s)")
            if attempt < max_retries:
                print(f"    第 {attempt} 次重试...")
                time.sleep(5)
                continue
            return None
        except Exception as e:
            print(f"  ⚠ Ollama 调用失败: {e}")
            if attempt < max_retries:
                print(f"    第 {attempt} 次重试...")
                time.sleep(5)
                continue
            return None
    return None


def _strip_thinking(text):
    """清理 qwen3.5 思维链模型可能输出的思考过程文本"""
    thinking_markers = [
        'Thinking Process:', 'Thinking process:',
        'Let me analyze', "Let's analyze",
    ]
    has_thinking = any(marker in text for marker in thinking_markers)
    if not has_thinking:
        return text

    # 策略1: 查找 Final Answer / 最终答案 标记
    for marker in ['Final Answer:', '**Final Answer:**', '最终答案', 'Final Output:']:
        idx = text.find(marker)
        if idx >= 0:
            after = text[idx + len(marker):].strip()
            if len(after) > 50:
                return after

    # 策畧2: 找到思维过程结束后的中文正文
    # 思维过程通常是编号列表/英文/标记，正文是密集的中文段落
    lines = text.split('\n')
    chinese_block_start = None
    chinese_consecutive = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        # 跳过思维链常见的编号行和英文行
        if re.match(r'^\s*\d+[\.\)]\s', stripped) or re.match(r'^\s*[*\-]\s', stripped):
            chinese_consecutive = 0
            continue
        # 检查是否为密集中文行（≥10个中文字符且中文占比高）
        chinese_chars = len(re.findall(r'[\u4e00-\u9fff]', stripped))
        total_chars = len(stripped)
        if total_chars > 0 and chinese_chars >= 10 and chinese_chars / total_chars > 0.5:
            chinese_consecutive += 1
            if chinese_consecutive >= 2 and chinese_block_start is None:
                # 找到连续2行密集中文，这里就是正文开始
                chinese_block_start = i - 1
        else:
            if chinese_block_start is None:
                chinese_consecutive = 0

    if chinese_block_start is not None:
        cleaned = '\n'.join(lines[chinese_block_start:]).strip()
        if len(cleaned) > 50:
            return cleaned

    # 策略3: 查找中文标题
    match = re.search(r'\n(## [\u4e00-\u9fff])', text)
    if match:
        cleaned = text[match.start():].strip()
        if len(cleaned) > 50:
            return cleaned

    # 策略4 (降级): 提取所有包含中文的行，过滤思考残余
    chinese_lines = []
    for line in text.split('\n'):
        stripped = line.strip()
        if re.match(r'^\s*\d+[\.\)]\s', stripped) or re.match(r'^\s*[*\-]\s', stripped):
            continue
        if re.match(r'^\s*(?:Analyze|Evaluate|Draft|Task|Input|Length|Requirement|Note|Key|Refin|Wait|Let|I should|I need|This is|Sum|Total|Attempt|Character|Trim)', stripped, re.IGNORECASE):
            continue
        if re.search(r'(?:Draft|Revised|Refined|Attempt|Trimming|Refining|Rewriting|Adjusting)', stripped):
            chinese_in_line = len(re.findall(r'[\u4e00-\u9fff]', stripped))
            if chinese_in_line < 20:
                continue
        chinese_chars = len(re.findall(r'[\u4e00-\u9fff]', stripped))
        if chinese_chars >= 5:
            chinese_lines.append(stripped)
    if chinese_lines:
        cleaned = '\n'.join(chinese_lines).strip()
        if len(cleaned) > 30:
            return cleaned

    return text


def _dedup_sentences(line):
    """句级去重：检测重复句子并截断"""
    # 按中文句号分割
    sentences = re.split(r'([。！？])', line)
    # 重新配对句子与标点
    paired = []
    i = 0
    while i < len(sentences):
        s = sentences[i]
        if i + 1 < len(sentences) and sentences[i + 1] in ('。', '！', '？'):
            paired.append(s + sentences[i + 1])
            i += 2
        else:
            if s:
                paired.append(s)
            i += 1
    if not paired:
        return line

    seen_bigrams = []
    unique = []
    # 全文字符集（用于检测改写式重复）
    all_cn_chars = set()

    def _bigrams(s):
        """提取中文字符的连续二字组合"""
        cn_chars = re.findall(r'[\u4e00-\u9fff]', s)
        return set(tuple(cn_chars[i:i+2]) for i in range(len(cn_chars) - 1)) if len(cn_chars) > 1 else set()

    def _is_similar(s, threshold=0.5):
        """检查句子是否与已有句子相似（bigram级）"""
        bg = _bigrams(s)
        if not bg:
            return False
        for prev_bg in seen_bigrams:
            overlap = len(bg & prev_bg)
            if overlap / max(len(bg), 1) > threshold:
                return True
        return False

    def _is_paraphrase(s, threshold=0.65):
        """检查句子是否是已有内容的改写（字符级重叠）"""
        if not all_cn_chars:
            return False
        chars = set(re.findall(r'[\u4e00-\u9fff]', s))
        if not chars:
            return False
        overlap = len(chars & all_cn_chars)
        return overlap / len(chars) > threshold

    for sent in paired:
        # 去掉引号包裹（含中英文引号）
        clean = sent.strip().strip('""\'\'\u201c\u201d\u300c\u300d')
        cn = len(re.findall(r'[\u4e00-\u9fff]', clean))
        # 跳过短句子中的元内容（Total、->、Cut:等）
        if cn < 10 and re.search(r'(?:Total|->|Cut:|\d+\s*chars?|\(\d+\))', clean, re.IGNORECASE):
            continue
        if cn < 3:
            unique.append(sent)
            continue
        fp = re.sub(r'[\s""\'\'\u201c\u201d]+', '', clean)[:20]
        bg = _bigrams(clean)
        if bg and (_is_similar(clean) or _is_paraphrase(clean)):
            break
        seen_bigrams.append(bg)
        all_cn_chars.update(re.findall(r'[\u4e00-\u9fff]', clean))
        unique.append(clean)
    return ''.join(unique)


def _clean_ai_output(text):
    """清理 AI 输出：提取首个有效段落，去重并去除思维链残余"""
    # 预处理: 截断 Draft 标记后的内容
    draft_match = re.search(r'\*?Draft:?\*?\s', text)
    if draft_match:
        before = text[:draft_match.start()].strip()
        if len(before) > 50:
            text = before

    # 逐行扫描，提取首个有效中文内容，遇到重复即停
    clean_lines = []
    seen = set()

    def _fingerprint(s):
        """取前40个字符作为指纹用于去重"""
        clean = re.sub(r'\s+', '', s)[:40]
        return clean

    for raw_line in text.split('\n'):
        line = raw_line.strip()
        if not line:
            continue

        cn = len(re.findall(r'[\u4e00-\u9fff]', line))
        if cn < 5:
            continue

        # 检查重复（前40字符指纹）
        fp = _fingerprint(line)
        if fp in seen:
            break

        # 检查是否含思维链标记
        if re.match(r'(?:Wait|Let me|Let\'s|I should|I need|It seems|One |Remove |Change |Looks |Also|Total|Cut\s|Note:|Key)', line, re.IGNORECASE):
            break
        if re.search(r'\*{0,2}(?:Draft|Revised|Refined|Expansion|Count|Attempt|Trimming|Refining|Rewriting)\*{0,2}\s*[:：]?', line, re.IGNORECASE):
            continue
        if re.match(r'^\s*(?:\d+\s*\+\s*\d+|\(\d+\))', line):
            continue

        # 清理行内残余字符计数 (29), (78字符) 等
        line = re.sub(r'\s*[\(\uff08]\s*\d+\s*(?:chars?|characters?|字符|字)?\s*[\)\uff09]\s*', '', line)
        # 清理行内 "Total: ..." 残余
        line = re.sub(r'Total:.*$', '', line).strip()
        # 清理行内 "Change ... to ... (save N chars)" 残余
        line = re.sub(r'Change\s+".*?"\s+to\s+".*?".*$', '', line, flags=re.IGNORECASE).strip()
        line = re.sub(r'Remove\s+".*?".*$', '', line, flags=re.IGNORECASE).strip()

        # 句级去重：处理同一行内重复段落
        line = _dedup_sentences(line)
        if not line:
            continue

        seen.add(fp)
        clean_lines.append(line)

    if not clean_lines:
        return text.strip()

    result = ''.join(clean_lines)
    return result.strip()


# ==================== 报告组装 ====================
def build_appendix(data, current_data, cur_meta):
    """附录：指标定义、点位清单、缺失说明、规则版本、报告声明"""
    lines = ["## 附录\n", "### A 指标定义与计算口径\n"]
    lines.append("| 指标 | 定义 / 公式 | 说明 |")
    lines.append("|------|------------|------|")
    rows = [
        ('设备健康指数 HI', '100 - [30×min(1,越限率/3%) + 25×min(1,|Z|/4) + 20×min(1,波动系数/0.60) + 15×min(1,报警次数/5) + 10×min(1,max(0,寿命使用率-80%)/20%)]', '0-100，越高越健康；A≥85、B 75-85、C 60-75、D<60'),
        ('越限率', '电流 > 基线 + 3σ 的采样数 / 运行采样数', '基线由检测引擎 EMA(α=0.7) 维护'),
        ('负载率', '本月均流 / 个体基线', '>1 表示本月负载重于历史稳态'),
        ('离散度 Z', '(本月均流 - 个体基线) / 基线σ', '|Z|>2 视为明显偏离'),
        ('波动系数', 'P5-P95 分位距 / 均流', '剔除停机与启停过渡'),
        ('运行时长占比', '电流 >2.0A 采样数 / 总采样数', '乘 720 可换算为月度运行小时'),
        ('启停次数', '2A 阀值双向跨越次数 / 2', '2Hz 采样，窗口边界可能少计，仅作相对比较'),
        ('数据覆盖率', '实收采样 / (采样天数×24×7200×点位数)', '反映采集完整性'),
        ('报警闭环率', '已确认报警数 / 报警总数', '反映发现-确认-处理闭环程度'),
    ]
    for a, b, c in rows:
        lines.append(f"| {a} | {b} | {c} |")
    lines.append("")

    lines.append("**报警分级矩阵**\n")
    lines.append("| 类型 | 条件 | 等级 |")
    lines.append("|------|------|------|")
    lines.append("| 严重跳闸 | 满足跳闸且持续 ≥600s | 一级 |")
    lines.append("| 跳闸 | 持续 ≥60s | 二级 |")
    lines.append("| 跳闸 | 持续 <60s | 三级 |")
    lines.append("| 卡阻 | 持续 ≥30s | 二级 |")
    lines.append("| 卡阻 | 持续 <30s | 三级 |")
    lines.append("| 预警 / 趋势 | — | 四级 |")
    lines.append("")

    lines.append("### B 点位清单（按工段汇总）\n")
    groups = {}
    for name, aid in _ATTR_MAP.items():
        grp, _ = instance_to_group(name)
        g = groups.setdefault(grp or '-', {'n': 0, 'aid': []})
        g['n'] += 1
        g['aid'].append(aid)
    lines.append("| 工段 | 点位数 | attr_id 范围 |")
    lines.append("|------|--------|------------|")
    for grp in sorted(groups):
        g = groups[grp]
        lines.append(f"| {grp} | {g['n']} | {min(g['aid'])} ~ {max(g['aid'])} |")
    lines.append("")
    lines.append("*完整台账（instance_name / attr_id / GDMC）见 meter_ledger.csv（仅 1#ESP，145 行）；"
                 "个体基线见 roller_baselines.json；2150 产线台账为 detection_2150/meter_ledger_2150.csv，不属于本报告。*\n")

    lines.append("### C 数据缺失与限制说明\n")
    if cur_meta and cur_meta.get('attempts'):
        theo = cur_meta.get('theoretical') or 0
        samples = cur_meta.get('samples_total') or 0
        cov = samples / theo * 100 if theo else 0
        lines.append(f"- 本月采样 {len(cur_meta.get('days') or [])} 天，"
                     f"请求 {cur_meta['ok']}/{cur_meta['attempts']} 成功，"
                     f"失败 {cur_meta.get('failed', 0)} 个窗口，"
                     f"数据覆盖率 {cov:.1f}%。")
        if cur_meta.get('failed'):
            lines.append("- 失败窗口对应时段数据缺失，未参与统计；若连续多窗口失败需检查接口可用性。")
        if cur_meta.get('truncated'):
            lines.append(f"- {cur_meta['truncated']} 个窗口命中单点位 10000 条上限，可能存在截断。")
    else:
        lines.append("- 本月未执行电流采集（--no-current 或采集失败），电流类指标不可用。")
    lines.append("- 转速点位（ZS1-ZS5）为工段级数据，未参与单辊分析；单辊转速/线速度无测点。")
    lines.append("- 工艺参数（钢种、规格、轧制节奏、温度）未接入，无法做工况归一化，"
                 "跨月对比需考虑产品结构差异。")
    lines.append("- 报警表未存峰值电流等数值字段，本报告峰值从描述文本解析，可能存在缺失。")
    lines.append("- 月报为抽样分析（整月均匀取样），非全量连续统计，极短时异常可能未被覆盖。\n")

    lines.append("### D 检测规则版本\n")
    lines.append("| 项目 | 取值 |")
    lines.append("|------|------|")
    lines.append("| 检测引擎 | comprehensive_detection_v6 |")
    lines.append("| 检测周期 | 300 秒 |")
    lines.append("| 跳闸 | 组均流 >3.0A 且自身 <0.7A 连续 ≥3s |")
    lines.append("| 严重跳闸 | 满足跳闸且持续 ≥600s |")
    lines.append("| 卡阻 | 电流 >组均×1.30 且差值 >5.0A 持续 ≥3s |")
    lines.append("| 趋势 | 偏差 >kσ 且线性斜率 >0.002A/s 持续 ≥60s |")
    lines.append("| 基线 EMA | α=0.7；预警 k=3.0（兜底 2.0） |")
    lines.append("| 去重窗口 | 5 分钟 |")
    lines.append("")

    lines.append("### E 报告声明\n")
    disc = build_disclaimers().split('\n', 1)[-1].replace('---', '').strip()
    lines.append(disc)
    lines.append("")
    return '\n'.join(lines)


def generate_report(year, month, data, current_data, ehm_data=None, ai_analysis=None,
                    comparison=None, cur_meta=None, health=None):
    if health is None:
        health = compute_health(data, current_data, ehm_data)
    sections = []
    sections.append(build_cover(year, month))
    # 一页纸摘要
    sections.append(build_one_pager(data, comparison, current_data, cur_meta, ehm_data,
                                    health, year, month))
    # 1 数据与口径
    sections.append(build_data_quality(cur_meta, data))
    sections.append(build_fault_scope())
    # 2 健康总览 / 3 KPI
    sections.append(build_health_section(health, current_data))
    sections.append(build_kpi_section(current_data, cur_meta))
    # 4-6 报警分析
    sections.append(build_stats_section(data, year, month, comparison))
    sections.append(build_alert_detail_table(data, current_data))
    time_dist = build_time_distribution(data)
    if time_dist:
        sections.append(time_dist)
    # 7 电流状态 / 8 设备寿命
    sections.append(build_current_analysis_section(current_data))
    sections.append(build_replacement_section(data, year, month, ehm_data))

    if ai_analysis:
        sections.append("## 9 AI 运维分析\n")
        sections.append(ai_analysis)
        sections.append("")

    # 10 行动计划
    sections.append(build_action_items(data, ehm_data, health))
    sections.append(build_appendix(data, current_data, cur_meta))

    sections.append("---\n*本报告由 ESP 层冷辊道智能监控系统自动生成*")
    return '\n'.join(sections)


def main():
    parser = argparse.ArgumentParser(description='ESP层冷辊道月度分析报告')
    parser.add_argument('--month', help='指定月份 YYYY-MM')
    parser.add_argument('--no-ai', action='store_true', help='不调用AI')
    parser.add_argument('--model', default=OLLAMA_MODEL)
    parser.add_argument('--output', choices=['md', 'docx'], default='md')
    parser.add_argument('--no-current', action='store_true', help='跳过电流分析')
    args = parser.parse_args()

    if args.month:
        year, month = map(int, args.month.split('-'))
    else:
        today = datetime.date.today()
        year, month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)

    print(f"{'='*60}\nESP层冷辊道月度分析报告生成\n{'='*60}")
    print(f"报告月份：{year}年{month}月")

    start, end = get_month_range(year, month)
    print(f"时间范围：{start} ~ {end}\n")

    print("📊 正在查询月度报警数据...")
    data = query_monthly_data(start, end)
    print(f"  查询到 {data['total']} 条报警记录")

    # 环比查询
    comparison = None
    prev_year, prev_month = _get_prev_month(year, month)
    try:
        print(f"📊 正在查询上月数据（{prev_year}年{prev_month}月）...")
        prev_start, prev_end = get_month_range(prev_year, prev_month)
        prev_data = query_monthly_data(prev_start, prev_end)
        comparison = build_comparison(data, prev_data)
        print(f"  环比对比完成：上月 {prev_data['total']} 条")
    except Exception as e:
        print(f"  ⚠ 上月数据查询失败: {e}")

    current_data = {}
    cur_meta = {}
    if not args.no_current:
        print("\n📈 正在获取电流数据...")
        top_rollers = [d['instance_name'] for d in data.get('device_stats', [])[:20]]
        current_data, cur_meta = fetch_current_analysis(year, month, top_rollers)
        if cur_meta.get('theoretical'):
            cov = cur_meta['samples_total'] / cur_meta['theoretical'] * 100
            print(f"  数据覆盖率 {cov:.1f}%（{cur_meta['ok']}/{cur_meta['attempts']} 个窗口成功）")

    print("\n🔧 正在获取 EHM 设备数据...")
    ehm_data = fetch_ehm_stats()

    data_summary_for_ai = None
    ai_analysis = None
    rule_analysis = None
    if not args.no_ai:
        print("\n🤖 正在调用 AI 生成分析...")
        data_summary_for_ai = build_data_summary(data, current_data, ehm_data, year, month)
        # 先用规则模板生成一份兜底文本，AI 某段失败时逐段替换，避免报告出现空段
        rule_analysis = generate_rule_based_analysis(data, current_data, ehm_data, year, month)
        ai_analysis = generate_ai_analysis(data_summary_for_ai, year, month, args.model,
                                           _split_sections(rule_analysis))
        if ai_analysis:
            print("  ✅ AI 分析完成")
        else:
            print("  ⚠ AI 分析未生成，使用规则模板兜底")

    # 规则模板兜底（确保报告始终有分析内容）
    if not ai_analysis:
        print("\n📝 生成规则模板分析...")
        ai_analysis = rule_analysis or generate_rule_based_analysis(
            data, current_data, ehm_data, year, month)

    # 生成图表
    charts = {}
    health = compute_health(data, current_data, ehm_data)
    if not args.no_current:
        print("\n📊 正在生成报告图表...")
        charts = generate_charts(data, current_data, year, month, health=health)

    print("\n📄 正在组装报告...")
    report = generate_report(year, month, data, current_data, ehm_data, ai_analysis, comparison,
                             cur_meta=cur_meta, health=health)

    os.makedirs(REPORT_DIR, exist_ok=True)

    if args.output == 'docx':
        try:
            from docx import Document
            from docx.shared import Pt, Inches
            from docx.enum.text import WD_ALIGN_PARAGRAPH
            doc = Document()
            style = doc.styles['Normal']
            style.font.name = '微软雅黑'
            style.font.size = Pt(11)

            # 收集表格行用于渲染 Word 表格
            md_lines = report.split('\n')
            table_buf = []

            def flush_table():
                if len(table_buf) >= 3:
                    header = [c.strip() for c in table_buf[0].split('|')[1:-1]]
                    rows_data = []
                    for tl in table_buf[2:]:
                        cells = [c.strip() for c in tl.split('|')[1:-1]]
                        rows_data.append(cells)
                    if header and rows_data:
                        tbl = doc.add_table(rows=1 + len(rows_data), cols=len(header))
                        tbl.style = 'Table Grid'
                        for j, h in enumerate(header):
                            tbl.rows[0].cells[j].text = h
                        for ri, rd in enumerate(rows_data):
                            for j, c in enumerate(rd):
                                if j < len(header):
                                    tbl.rows[ri + 1].cells[j].text = c
                        doc.add_paragraph('')
                table_buf.clear()

            def add_formatted_para(doc, text, style=None):
                """添加段落并处理 **粗体** 和 *斜体* 标记"""
                p = doc.add_paragraph(style=style) if style else doc.add_paragraph()
                # 按 ** 分割处理粗体
                parts = re.split(r'\*\*', text)
                for i, part in enumerate(parts):
                    if i % 2 == 1:
                        # 粗体部分
                        p.add_run(part).bold = True
                    else:
                        # 普通文本，检查 *斜体*
                        italic_parts = re.split(r'(?<!\*)\*(?!\*)', part)
                        for j, ip in enumerate(italic_parts):
                            if j % 2 == 1:
                                p.add_run(ip).italic = True
                            else:
                                if ip:
                                    p.add_run(ip)
                return p

            for line in md_lines:
                s = line.strip()
                if s.startswith('|') and s.endswith('|') and len(s) > 2:
                    table_buf.append(s)
                    continue
                else:
                    flush_table()
                if not s or s == '---':
                    continue
                if s.startswith('# '):
                    p = doc.add_heading(s[2:], level=0)
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                elif s.startswith('## '):
                    doc.add_heading(s[3:], level=1)
                elif s.startswith('### '):
                    doc.add_heading(s[4:], level=2)
                elif s.startswith('- '):
                    add_formatted_para(doc, s[2:], style='List Bullet')
                elif s.startswith('**') and s.endswith('**'):
                    p = doc.add_paragraph()
                    p.add_run(s[2:-2]).bold = True
                elif '**' in s:
                    add_formatted_para(doc, s)
                elif s.startswith('*') and s.endswith('*'):
                    p = doc.add_paragraph()
                    p.add_run(s.strip('*')).italic = True
                else:
                    doc.add_paragraph(s)
            flush_table()

            # 嵌入图表
            if charts:
                doc.add_page_break()
                doc.add_heading('数据可视化图表', level=1)
                chart_order = [
                    ('health', '设备健康指数分布'),
                    ('daily', '报警日趋势'),
                    ('type_pie', '报警类型分布'),
                    ('current_bar', '辊道平均电流分布'),
                ]
                for key, title in chart_order:
                    if key in charts:
                        doc.add_heading(title, level=2)
                        doc.add_picture(charts[key], width=Inches(6))
                        doc.add_paragraph('')

            filename = f"日照1#ESP层冷辊道电机电流分析月度报告{year}年{month:02d}月.docx"
            filepath = os.path.join(REPORT_DIR, filename)
            try:
                doc.save(filepath)
            except PermissionError:
                # 文件被占用，加时间戳
                ts = datetime.datetime.now().strftime('%m%d_%H%M')
                filename = f"日照1#ESP层冷辊道电机电流分析月度报告{year}年{month:02d}月_{ts}.docx"
                filepath = os.path.join(REPORT_DIR, filename)
                doc.save(filepath)
            print(f"  ✅ Word 报告已保存: {filepath}")
        except ImportError:
            print("  ⚠ python-docx 未安装，回退到 Markdown")
            args.output = 'md'

    if args.output == 'md':
        filepath = os.path.join(REPORT_DIR, f"月度报告_{year}_{month:02d}.md")
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(report)
        print(f"  ✅ Markdown 报告已保存: {filepath}")

    print(f"\n{'='*60}\n报告生成完成！\n{'='*60}")


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print(f"❌ 生成失败: {e}")
        import traceback
        traceback.print_exc()
