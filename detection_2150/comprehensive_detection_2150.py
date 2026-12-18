"""2150 产线层冷辊道/卷取机独立异常检测引擎（2150-v1）

与 ESP 检测体系完全隔离：
  - 不 import comprehensive_detection_v3/v5/v6，不共享任何阈值/基准/权重
  - 台账: detection_2150/meter_ledger_2150.csv（388 点位，逐点检测不求和）
  - 描述: detection_2150/point_desc_2150.json（xlsx 中文原文）
  - 基准: detection_2150/roller_baselines_2150.json（自动更新，禁止手改）
  - 报警: laminar_rt_db.roller_alerts_2150（独立表，description 带 [2150-v1] 前缀）
  - 日志: detection_2150/comprehensive_detection_2150.log + 控制台

2150 现场约束（与 ESP 的差异）：
  - 无转速点位 → 用电流状态机（INVALID/CONSTANT/ACTIVE）+ 活跃度门控替代转速停机过滤
  - 数据未上传/调试中会出现 0 值与负值常量 → 默认按"未上传空闲态"处理（CONSTANT 不报警，
    不参与 R1 跳闸判定；0.2A 等正的近零常量仍可能是真实跳闸残余电流，保留判定），
    abs_mode 开关置 True 后按 |I| 幅值规则检测（现场确认 CT 极性后切换，无需改代码）
  - 层流电机（R2150G{g}-{seq}M{m}）：peer = 同辊道其余电机；卷取机（R2150JQ*）无 peer 规则

规则（阈值沿用 ESP 经验包，已经用户确认）：
  R1 跳闸/严重跳闸: peer 中位 ≥3.0A 且自身 <0.7A 持续 ≥3s（严重 ≥600s）
  R2 卡阻(仅层流): 电流 > peer中位×1.30 且差值 >5.0A 持续 ≥5s
  R3 电流持续升高: 个体 EMA 基准 + kσ（k=2.5, σ封顶0.8），30s 窗口斜率>0.005A/s、
     R²≥0.70、单调性≥0.65、升幅≥0.3A（无转速稳态识别：局部斜率<0.01A/s + 个体[p5,p95]）
  R4 停转候选(info): ACTIVE→近0常量 且 peer 活跃 ≥60s
  R5 共性问题: 同组同类 ≥60% 且 ≥5 点（卷取机组 ≥3 点）→ 合并为一条
  R6 采集异常(info): 连续 3 个周期 INVALID
  R7 高电流报警: 电流 > 每点位独立绝对阈值（DB meter_ledger.high_threshold，默认 25.0A）持续 ≥5s
  R8 停机序列抑制: 跳闸/停转候选告警结束后 180s 内，全线活跃比例较告警前下降 ≥25%
     且绝对活跃比例 ≤35% → 判为停机序列先兆，不报

用法：
  python comprehensive_detection_2150.py            # 常驻循环（300s 周期，启动延迟 150s 错峰 ESP）
  python comprehensive_detection_2150.py --once     # 只跑一轮（调试）
凭据：环境变量 ESP_DB_HOST/PORT/USER/PASSWORD/NAME、ESP_API_APPKEY（与 ESP 共用库但表独立）
"""

import numpy as np
import pandas as pd
import datetime
import os
import sys
import json
import threading
import pymysql
import logging
import csv
import requests
import time
import signal
import argparse

# ==================== 可配置阈值（ESP 经验兼容包） ====================
CONFIG = {
    # 电流状态机
    'constant_std_threshold': 0.01,   # 窗口 std < 0.01A 判定常量态（含 0/负值常量=未上传空闲）
    'min_valid_samples': 10,          # 窗口有效样本下限，低于则 INVALID
    'stale_minutes': 15,              # 缓存降级数据最大陈旧时间（分钟）
    # 活跃度门控
    'line_idle_active_ratio': 0.10,   # 全线 ACTIVE 点位比例 < 10% → 判定整线空闲，抑制 peer 规则
    'group_idle_active_ratio': 0.30,  # 组内活跃辊道比例 < 30% → 该组抑制 peer 规则
    # R1 跳闸（peer=同辊道其余电机）
    'trip_peer_threshold': 3.0,
    'trip_self_threshold': 0.7,
    'trip_min_duration': 3,
    'trip_severe_duration': 600,
    'trip_ignore_nonpositive_constant': True,   # 0/负值常量（未上传空闲）不参与跳闸判定
    'trip_exclude_negative_values': True,       # abs_mode=False 时负值不参与跳闸掩码
    # R2 卡阻（仅层流电机）
    'block_relative_threshold': 1.30,
    'block_diff_threshold': 8.0,      # 2150 组内 std≈3A，正常负载变化差值可达 5~7A，提高到 8A 避免误报
    'block_min_duration': 5,
    # R3 趋势预警（个体化 EMA + kσ）
    'warning_sigma_multiplier': 2.5,
    'warning_sigma_cap': 1.5,         # 2150 实测 std≈3.0A，封顶需放宽（ESP 为 0.8A）
    'warning_min_sigma': 0.3,         # 2150 波动大，σ下限适当提高防过敏感
    'warning_min_duration': 30,
    'warning_trend_slope': 0.005,
    'warning_analysis_window': 30,
    'warning_min_r2': 0.70,
    'warning_min_monotonicity': 0.65,
    'warning_min_rise': 0.3,
    # 无转速稳态识别（替代 ESP 的转速>30rpm 条件）
    'baseline_stable_slope': 0.10,       # 2150 负载波动大，允许 0.1A/s 变化视为稳态（ESP 为 0.01）
    'baseline_slope_window': 5,
    'baseline_min_samples': 30,       # 冷启动：累计稳态样本 ≥30 才启用预警
    'baseline_min_current_fallback': 3.0,   # 2150 实测活跃点 p5≈3.4A，过滤转换态
    'baseline_max_current_fallback': 15.0,  # 2150G10 中位数 8.8A / p95 11.6A，窗口需覆盖正常工作区
    'baseline_ema_alpha_base': 0.7,
    'baseline_ema_max_samples': 1000,
    'baseline_persist_file': 'roller_baselines_2150.json',
    # R4 停转候选
    'stop_candidate_min_duration': 60,
    'stop_candidate_zero_threshold': 0.7,
    'stop_candidate_active_threshold': 1.0,
    # R5 共性问题
    'common_ratio': 0.6,
    'common_min_points': 5,
    'common_min_points_coiler': 3,
    # R6 采集异常
    'invalid_streak_alert': 3,
    # R8 停机序列回溯抑制：跳闸/停转候选告警结束后若全线快速降载，判定为停机序列而非独立故障
    'shutdown_suppress_enabled': True,
    'shutdown_lookahead_seconds': 180,      # 告警结束后向后观察窗口
    'shutdown_pre_seconds': 120,            # 告警前参照窗口（取其中位活跃比例）
    'shutdown_ratio_drop': 0.25,            # 活跃比例相对告警前下降 ≥ 此值
    'shutdown_line_ratio_floor': 0.35,      # 且绝对活跃比例 ≤ 此值 → 判定停机序列
    'shutdown_active_current': 2.0,         # 单点活跃判定电流(A)
    # 数据库（独立表）
    'alert_table': 'roller_alerts_2150',
    'db_dedup_minutes': 5,
    'merge_gap_seconds': 300,
    # 检测周期
    'interval_seconds': 300,
    'window_minutes': 10,
    'start_delay_seconds': 150,       # 启动延迟，与 ESP 5 分钟周期错峰
    # API
    'api_batch_limit': 100,           # 每批点位数（≤210 硬限制，取 100 留余量）
    'api_retries': 3,
    'api_timeout': 60,
    # R7 高电流绝对阈值（从 DB meter_ledger.high_threshold 列读取每点位独立值）
    'high_threshold_enabled': True,
    'high_threshold_min_duration': 30,   # 过滤短暂负载尖峰，真实过流应持续 ≥30s
    # 极性模式：False=负值/0常量按未上传空闲态（默认）；True=按 |I| 幅值检测（现场确认后置 True）
    'abs_mode': False,
    'graceful_shutdown': True,
    'detector_version': '2150-v1',
}

# ==================== 分层冷/卷取机独立参数组 ====================
# 未列出的键回退到 CONFIG 全局值
PARAM_SETS = {
    'laminar': {
        # 层冷电机（R2150G*）：实测中位 8.8A / p95 11.6A / std 3.07A，存在周期性负载锯齿波
        'baseline_min_current_fallback': 3.0,
        'baseline_max_current_fallback': 15.0,
        'baseline_stable_slope': 0.10,
        'warning_sigma_cap': 1.5,
        'warning_min_sigma': 0.3,
        'block_diff_threshold': 12.0,     # 正常负载切换 peer 差值可达 8~10A，提高到 12A
        'block_relative_threshold': 1.50, # 锯齿波峰值/谷值比可达 2.0，提高到 1.5 过滤
        'block_min_duration': 15,         # 瞬时负载尖峰只持续 3~5s，真卡阻持续 ≥15s
    },
    'coiler': {
        # 卷取机（R2150JQ*）：实测范围 6~22A，波动更大，无 peer 规则
        'baseline_min_current_fallback': 3.0,
        'baseline_max_current_fallback': 30.0,
        'baseline_stable_slope': 0.15,
        'warning_sigma_cap': 2.5,
        'warning_min_sigma': 0.5,
        'block_diff_threshold': 10.0,   # 卷取机无 peer，此值实际不触发，保守设高
    },
}


def get_param(key, kind=None):
    """获取参数值：优先取 kind 专属组，否则回退 CONFIG 全局"""
    if kind and kind in PARAM_SETS and key in PARAM_SETS[kind]:
        return PARAM_SETS[kind][key]
    return CONFIG[key]

_CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
LEDGER_PATH = os.path.join(_CURRENT_DIR, 'meter_ledger_2150.csv')
DESC_PATH = os.path.join(_CURRENT_DIR, 'point_desc_2150.json')
CACHE_PATH = os.path.join(_CURRENT_DIR, 'current_data_cache_2150.json')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(_CURRENT_DIR, 'comprehensive_detection_2150.log'), encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger('detection_2150')

ALERT_PRIORITY = {
    '严重跳闸报警': 6, '跳闸报警': 5, '卡阻报警': 4, '高电流报警': 4,
    '电流持续升高': 3, '停转候选': 2, '采集异常': 1,
}


def _mag(values):
    """幅值序列：abs_mode 开启后取 |I|，否则原值（负值常量默认视为未上传空闲态）"""
    return np.abs(values) if CONFIG['abs_mode'] else values


# ==================== 台账与描述 ====================

def load_ledger(csv_path=None):
    """加载 2150 独立台账，附加 kind/roller_key 元信息

    kind: laminar=层流电机（R2150G{g}-{seq}M{m}），coiler=卷取机（R2150JQ*）
    roller_key: 层流电机所属辊道（R2150G{g}-{seq}）；卷取机为自身 instance_name
    """
    csv_path = csv_path or LEDGER_PATH
    points = []
    with open(csv_path, 'r', encoding='utf-8') as f:
        for row in csv.DictReader(f):
            name = row.get('instance_name', '')
            attr_id = row.get('attr_id', '')
            gdmc = row.get('GDMC', '')
            if not name or not attr_id or not gdmc.startswith('2150'):
                continue
            if name.startswith('R2150G') and 'M' in name:
                kind = 'laminar'
                roller_key = name.rsplit('M', 1)[0]
            else:
                kind = 'coiler'
                roller_key = name
            points.append({
                'id': row.get('id', ''), 'instance_name': name, 'attr_id': attr_id,
                'GDMC': gdmc, 'kind': kind, 'roller_key': roller_key,
            })
    return points


def load_desc(desc_path=None):
    """加载点位中文描述（xlsx 原文），失败降级为空 dict（描述回退 instance_name）"""
    try:
        with open(desc_path or DESC_PATH, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f'点位描述加载失败，降级为 instance_name: {e}')
        return {}


# ==================== 数据采集（分批 + 重试 + 缓存降级） ====================

def _api_request(attr_ids, start_ts, end_ts):
    """单批 queryByAttrIds 请求，3 次退避重试"""
    api_url = ('https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/queryByAttrIds'
               f"?appKey={os.environ.get('ESP_API_APPKEY', '240622160158015900001')}")
    payload = {'map': {str(a): None for a in attr_ids}, 'startTime': str(start_ts), 'endTime': str(end_ts)}
    last_err = None
    for i in range(1, CONFIG['api_retries'] + 1):
        try:
            resp = requests.post(api_url, json=payload, timeout=CONFIG['api_timeout'])
            if resp.status_code != 200:
                last_err = f'HTTP {resp.status_code}'
            else:
                data = resp.json()
                if str(data.get('code')) != '0':
                    last_err = f"code={data.get('code')} {data.get('message')}"
                else:
                    records = data.get('data', [])
                    if isinstance(records, list):
                        return records, None
                    last_err = 'data 非数组'
        except Exception as e:
            last_err = str(e)
        if i < CONFIG['api_retries']:
            time.sleep(0.8 * i)
    return None, last_err


def fetch_current_data(ledger, start_ts, end_ts):
    """分批拉取电流 → {instance_name: 1s 重采样 DataFrame}；全部失败时降级读缓存"""
    device_map = {p['attr_id']: p['instance_name'] for p in ledger}
    attr_ids = list(device_map.keys())
    all_records = []
    failed_batches = 0
    ok_batches = 0
    limit = CONFIG['api_batch_limit']
    for i in range(0, len(attr_ids), limit):
        batch = attr_ids[i:i + limit]
        records, err = _api_request(batch, start_ts, end_ts)
        if err is not None:
            failed_batches += 1
            logger.warning(f'API 批次 {i // limit + 1} 失败（{len(batch)} 点）: {err}')
        else:
            ok_batches += 1
            all_records.extend(records)
        time.sleep(0.3)
    if ok_batches == 0:
        logger.warning('API 全部批次请求失败，尝试降级使用缓存数据')
        return _load_cache(end_ts)
    if failed_batches:
        logger.warning(f'{failed_batches} 个批次失败，本轮仅用成功批次数据（缺失点位按 INVALID 处理）')
    if not all_records:
        # 请求成功但窗口内无数据（如采集未启用时段）：不属于故障，不走缓存降级，本轮按 INVALID 处理
        logger.info('API 请求成功但窗口内无数据（采集未启用或停机时段），本轮点位按 INVALID 处理')
        return {}
    all_records.sort(key=lambda r: int(r.get('time', 0)))
    rows = []
    for record in all_records:
        try:
            ts = int(record.get('time', 0))
            if ts == 0:
                continue
            time_dt = pd.to_datetime(ts / 1000, unit='s') + datetime.timedelta(hours=8)
            for key, val in record.items():
                if key == 'time' or val is None:
                    continue
                name = device_map.get(key)
                if name:
                    rows.append({'instance_name': name, 'time': time_dt, 'current': float(val)})
        except Exception as e:
            logger.warning(f'解析记录出错: {e}')
    if not rows:
        logger.info('时间范围内无有效数值记录，本轮点位按 INVALID 处理')
        return {}
    df = pd.DataFrame(rows)
    roller_data = {}
    for name, g in df.groupby('instance_name'):
        s = g.set_index('time')['current'].sort_index()
        roller_data[name] = s.resample('1s').mean().to_frame()
    logger.info(f'成功加载 {len(roller_data)}/{len(ledger)} 个点位的电流数据')
    _save_cache(roller_data, end_ts)
    return roller_data


def _save_cache(roller_data, end_ts):
    """缓存本轮数据供 API 失败降级（只保留最近 2 分钟样本，控制体积）"""
    try:
        cutoff = pd.to_datetime(end_ts / 1000, unit='s') + datetime.timedelta(hours=8) - datetime.timedelta(minutes=2)
        cache = {'saved_ts': end_ts, 'points': {}}
        for name, df in roller_data.items():
            tail = df[df.index >= cutoff]['current'].dropna()
            cache['points'][name] = [[int(t.timestamp() * 1000), float(v)] for t, v in tail.items()]
        tmp = CACHE_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(cache, f)
        os.replace(tmp, CACHE_PATH)
    except Exception as e:
        logger.warning(f'缓存写入失败（不影响检测）: {e}')


def _load_cache(end_ts):
    """降级读缓存；陈旧超过 stale_minutes 则弃用（返回空，本轮跳过）"""
    try:
        with open(CACHE_PATH, 'r', encoding='utf-8') as f:
            cache = json.load(f)
        age_min = (end_ts - cache.get('saved_ts', 0)) / 60000
        if age_min > CONFIG['stale_minutes']:
            logger.warning(f'缓存已陈旧 {age_min:.1f} 分钟（>{CONFIG["stale_minutes"]}），本轮跳过检测')
            return {}
        roller_data = {}
        for name, samples in cache.get('points', {}).items():
            if not samples:
                continue
            idx = pd.to_datetime([s[0] for s in samples], unit='ms') + datetime.timedelta(hours=8)
            roller_data[name] = pd.DataFrame({'current': [s[1] for s in samples]}, index=idx)
        logger.info(f'降级使用缓存数据: {len(roller_data)} 个点位（陈旧 {age_min:.1f} 分钟）')
        return roller_data
    except Exception as e:
        logger.warning(f'缓存读取失败: {e}')
        return {}


# ==================== 电流状态机 ====================

def classify_state(df):
    """INVALID=无/不足数据；CONSTANT=常量态（std<0.01A，含 0/负值常量=未上传空闲）；ACTIVE=其余"""
    if df is None or df.empty:
        return 'INVALID'
    values = df['current'].dropna().values
    if len(values) < CONFIG['min_valid_samples']:
        return 'INVALID'
    if float(np.std(values)) < CONFIG['constant_std_threshold']:
        return 'CONSTANT'
    return 'ACTIVE'


# ==================== 基准值存储（独立文件，原子写入） ====================

class BaselineStore2150:
    """2150 个体基准持久化（线程安全 + tmp+rename 原子写入）

    每点位条目: {baseline, std, stable_min, stable_max, samples, invalid_streak, ...}
    绝不触碰 ESP 的 roller_baselines.json。
    """

    def __init__(self, filepath=None):
        self._filepath = filepath or os.path.join(_CURRENT_DIR, CONFIG['baseline_persist_file'])
        self._data = {}
        self._lock = threading.Lock()
        self._load()

    def _load(self):
        if os.path.exists(self._filepath):
            try:
                with open(self._filepath, 'r', encoding='utf-8') as f:
                    self._data = json.load(f)
                logger.info(f'2150 基准: 加载 {len(self._data)} 个点位历史基准 ({self._filepath})')
            except Exception as e:
                logger.warning(f'2150 基准文件加载失败，冷启动: {e}')
                self._data = {}
        else:
            logger.info(f'2150 基准文件不存在，首次运行冷启动（累计 ≥{CONFIG["baseline_min_samples"]} 稳态样本后启用预警）')

    def save(self):
        with self._lock:
            tmp = self._filepath + '.tmp'
            try:
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(self._data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self._filepath)
                logger.info(f'2150 基准: 已保存 {len(self._data)} 个点位')
            except Exception as e:
                logger.error(f'2150 基准保存失败: {e}')
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except Exception:
                        pass

    def get(self, name):
        with self._lock:
            return self._data.get(name)

    def set(self, name, params):
        with self._lock:
            self._data[name] = params


def _slope_mask(values, kind=None):
    """局部斜率平缓掩码（稳态识别，替代 ESP 转速条件）"""
    n = len(values)
    half = get_param('baseline_slope_window', kind) // 2
    slopes = np.zeros(n)
    for i in range(half, n - half):
        w = values[i - half:i + half + 1]
        if len(w) >= 3:
            slopes[i] = np.polyfit(np.arange(len(w)), w, 1)[0]
    return np.abs(slopes) < get_param('baseline_stable_slope', kind)


def update_baseline(store, name, values, kind=None):
    """无转速稳态识别 + 两遍筛选 + EMA 融合，返回 (baseline, sigma, ready)

    稳态 = 局部斜率平缓 且落在个体 [p5,p95]（第一遍用 kind 专属窗口粗筛）。
    冷启动累计样本 < baseline_min_samples 时 ready=False（只学习不预警）。
    """
    hist = store.get(name) or {}
    n = len(values)
    min_samples = get_param('baseline_min_samples', kind)
    if n < min_samples:
        return hist.get('baseline'), hist.get('std'), False
    had_hist = hist.get('baseline') is not None
    mask = _slope_mask(values, kind)
    mask &= (values > get_param('baseline_min_current_fallback', kind)) & \
            (values < get_param('baseline_max_current_fallback', kind))
    if int(mask.sum()) >= min_samples:
        s1 = values[mask]
        lo, hi = float(np.percentile(s1, 5)), float(np.percentile(s1, 95))
        mask2 = _slope_mask(values, kind) & (values >= lo) & (values <= hi)
        if int(mask2.sum()) >= min_samples:
            mask = mask2
    steady = values[mask]
    if len(steady) < min_samples:
        return hist.get('baseline'), hist.get('std'), False
    win_base = float(np.median(steady))
    win_std = max(float(np.std(steady)), get_param('warning_min_sigma', kind))
    win_samples = len(steady)
    old_base = hist.get('baseline')
    old_std = hist.get('std')
    old_samples = int(hist.get('samples', 0))
    if old_base is None:
        new_base, new_std, total = win_base, win_std, win_samples
    else:
        # α 随累计样本递增：冷启动偏向新值，成熟后偏向历史（与 ESP v5 策略一致）
        progress = min(1.0, old_samples / get_param('baseline_ema_max_samples', kind))
        alpha = get_param('baseline_ema_alpha_base', kind) * progress + \
                (1 - get_param('baseline_ema_alpha_base', kind)) * (1 - progress)
        new_base = alpha * old_base + (1 - alpha) * win_base
        w_old = old_samples / max(old_samples + win_samples, 1)
        w_new = 1 - w_old
        merged_var = (w_old * (old_std or win_std) ** 2 + w_new * win_std ** 2
                      + w_old * w_new * (old_base - win_base) ** 2)
        new_std = max(float(np.sqrt(merged_var)), get_param('warning_min_sigma', kind))
        total = old_samples + win_samples
    store.set(name, {
        'baseline': new_base, 'std': new_std,
        'stable_min': float(np.percentile(steady, 5)), 'stable_max': float(np.percentile(steady, 95)),
        'samples': total, 'updated_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'invalid_streak': hist.get('invalid_streak', 0),
    })
    # 冷启动：首个窗口只学习不预警，需已有历史基准且累计样本达标才启用
    return new_base, new_std, had_hist and total >= min_samples


# ==================== 工具函数 ====================

def segments_from_mask(mask, index, min_duration):
    """布尔掩码 → 持续 ≥min_duration 秒的时间段列表 [(start_dt, end_dt, duration)]"""
    segments = []
    start_i = None
    for i, flag in enumerate(mask):
        if flag and start_i is None:
            start_i = i
        elif not flag and start_i is not None:
            dur = (index[i - 1] - index[start_i]).total_seconds() + 1
            if dur >= min_duration:
                segments.append((index[start_i], index[i - 1], dur))
            start_i = None
    if start_i is not None:
        dur = (index[len(mask) - 1] - index[start_i]).total_seconds() + 1
        if dur >= min_duration:
            segments.append((index[start_i], index[len(mask) - 1], dur))
    return segments


def _aligned_peer_median(df, peer_dfs):
    """同辊道其余电机电流的中位数序列（对齐到 df 时间轴）"""
    if not peer_dfs:
        return None
    combined = pd.concat([p['current'] for p in peer_dfs], axis=1)
    median = combined.median(axis=1)
    common = df.index.intersection(median.index)
    if len(common) == 0:
        return None
    return median.reindex(df.index, method='nearest')


# ==================== 单点位规则检测 ====================

def load_thresholds_from_db(db_connection):
    """从 meter_ledger 表读取 2150 点位的高电流阈值，返回 {instance_name: threshold} 字典"""
    thresholds = {}
    if db_connection is None:
        return thresholds
    try:
        db_connection.ping(reconnect=True)
        cursor = db_connection.cursor()
        cursor.execute(
            "SELECT instance_name, high_threshold FROM meter_ledger "
            "WHERE GDMC LIKE '2150%%' AND high_threshold IS NOT NULL")
        for row in cursor.fetchall():
            thresholds[row[0]] = float(row[1])
        cursor.close()
    except Exception as e:
        logger.warning(f'读取 high_threshold 失败（跳过 R7）: {e}')
    return thresholds


def detect_point(name, df, meta, peer_median, store, peer_rules_enabled, high_threshold=None):
    """对单点位执行 R1~R4/R6/R7，返回告警列表（R5 共性合并在 detect_all 层处理）"""
    alerts = []
    state = classify_state(df)
    entry = store.get(name) or {}

    # R6 采集异常：连续 INVALID 周期计数（跨周期持久化在基准文件中）
    if state == 'INVALID':
        streak = int(entry.get('invalid_streak', 0)) + 1
        entry['invalid_streak'] = streak
        store.set(name, entry)
        if streak == CONFIG['invalid_streak_alert']:
            now = df.index[-1] if df is not None and not df.empty else datetime.datetime.now()
            alerts.append({'alert_type': '采集异常', 'start_time': now, 'end_time': now,
                           'duration': 0, 'detail': f'连续 {streak} 个检测周期无有效数据'})
        return alerts
    if entry.get('invalid_streak', 0):
        entry['invalid_streak'] = 0
        store.set(name, entry)

    values = df['current'].values
    mag = _mag(values)
    index = df.index
    is_laminar = meta['kind'] == 'laminar'
    peer_vals = peer_median.values if peer_median is not None else None

    # 未上传空闲：0/负值常量不参与跳闸判定（正的小常量如 0.2A 仍可能是真实跳闸残余电流）
    idle_nonpositive_constant = False
    if state == 'CONSTANT' and len(values) > 0:
        try:
            idle_nonpositive_constant = bool(np.nanmax(values) <= 0.0)
        except Exception:
            idle_nonpositive_constant = False
    skip_trip_idle = idle_nonpositive_constant and CONFIG.get('trip_ignore_nonpositive_constant', True)

    # R1 跳闸 / 严重跳闸（peer 活跃而自身近零）
    if is_laminar and peer_rules_enabled and peer_vals is not None and not skip_trip_idle:
        if CONFIG.get('trip_exclude_negative_values', True):
            valid_self = mag >= 0  # abs_mode=False 时负值视为未上传/极性异常，不参与跳闸
        else:
            valid_self = np.ones(len(mag), dtype=bool)
        trip_mask = valid_self & (mag < CONFIG['trip_self_threshold']) & \
            (peer_vals >= CONFIG['trip_peer_threshold'])
        for st, en, dur in segments_from_mask(trip_mask, index, CONFIG['trip_min_duration']):
            if dur >= CONFIG['trip_severe_duration']:
                alerts.append({'alert_type': '严重跳闸报警', 'start_time': st, 'end_time': en, 'duration': dur,
                               'detail': f'peer 中位电流≥{CONFIG["trip_peer_threshold"]}A 期间自身<{CONFIG["trip_self_threshold"]}A'})
            else:
                alerts.append({'alert_type': '跳闸报警', 'start_time': st, 'end_time': en, 'duration': dur,
                               'detail': f'peer 中位电流≥{CONFIG["trip_peer_threshold"]}A 期间自身<{CONFIG["trip_self_threshold"]}A'})

        # R2 卡阻（仅层流电机）
        kind = meta['kind']
        block_mask = (mag > peer_vals * get_param('block_relative_threshold', kind)) & \
                     ((mag - peer_vals) > get_param('block_diff_threshold', kind))
        for st, en, dur in segments_from_mask(block_mask, index, CONFIG['block_min_duration']):
            alerts.append({'alert_type': '卡阻报警', 'start_time': st, 'end_time': en, 'duration': dur,
                           'detail': f'电流超 peer 中位 {get_param("block_relative_threshold", kind)} 倍且差值>{get_param("block_diff_threshold", kind)}A'})

        # R4 停转候选：窗口内由 ACTIVE 转为近零常量且 peer 持续活跃（info 级）
        active_mask = mag >= CONFIG['stop_candidate_active_threshold']
        if active_mask.any():
            last_active = int(np.where(active_mask)[0][-1])
            tail = slice(last_active + 1, len(values))
            tail_dur = (index[-1] - index[last_active]).total_seconds()
            if (tail_dur >= CONFIG['stop_candidate_min_duration']
                    and len(mag[tail]) > 0
                    and float(np.max(mag[tail])) < CONFIG['stop_candidate_zero_threshold']
                    and float(np.median(peer_vals[tail])) >= CONFIG['trip_peer_threshold']):
                alerts.append({'alert_type': '停转候选', 'start_time': index[last_active + 1], 'end_time': index[-1],
                               'duration': tail_dur, 'detail': '由运行转为近零电流且同辊道其余电机仍在运行'})

    # R7 高电流绝对阈值报警（每点位独立阈值，来自 DB meter_ledger.high_threshold）
    if CONFIG['high_threshold_enabled'] and high_threshold is not None and state == 'ACTIVE':
        high_mask = mag > high_threshold
        for st, en, dur in segments_from_mask(high_mask, index, CONFIG['high_threshold_min_duration']):
            alerts.append({'alert_type': '高电流报警', 'start_time': st, 'end_time': en, 'duration': dur,
                           'detail': f'电流超过绝对阈值 {high_threshold:.1f}A'})

    # R3 电流持续升高（个体化基准，CONSTANT 态不学习不预警）
    if state == 'ACTIVE':
        kind = meta['kind']
        baseline, sigma, ready = update_baseline(store, name, values, kind=kind)
        if ready and baseline is not None and sigma is not None:
            win = CONFIG['warning_analysis_window']
            if len(values) >= win:
                tail_vals = values[-win:]
                tail_t = np.arange(win, dtype=float)
                slope = float(np.polyfit(tail_t, tail_vals, 1)[0])
                threshold = baseline + get_param('warning_sigma_multiplier', kind) * \
                    min(sigma, get_param('warning_sigma_cap', kind))
                if slope > CONFIG['warning_trend_slope'] and float(np.mean(tail_vals)) > threshold:
                    corr = np.corrcoef(tail_t, tail_vals)[0, 1]
                    r2 = float(corr ** 2) if np.isfinite(corr) else 0.0
                    diffs = np.diff(tail_vals)
                    mono = float(np.mean(diffs > 0)) if len(diffs) else 0.0
                    rise = slope * win
                    if r2 >= CONFIG['warning_min_r2'] and mono >= CONFIG['warning_min_monotonicity'] \
                            and rise >= CONFIG['warning_min_rise']:
                        alerts.append({'alert_type': '电流持续升高', 'start_time': index[-win], 'end_time': index[-1],
                                       'duration': float(win), 'slope': slope, 'baseline': baseline,
                                       'detail': f'超基准 {float(np.mean(tail_vals)) - baseline:.2f}A（阈值 baseline+{get_param("warning_sigma_multiplier", kind)}σ）'})
    return alerts


# ==================== 全量检测（门控 + 共性合并 + 跨类型抑制） ====================

def detect_all(current_data, ledger, store, thresholds=None):
    """返回 (all_results, common_issues, meta_info)

    门控：整线 ACTIVE 比例 <10% → 抑制全部 peer 规则；组内活跃辊道 <30% → 该组抑制 peer 规则。
    thresholds: {instance_name: high_threshold_A} 字典，用于 R7 绝对阈值检测。
    """
    meta_by_name = {p['instance_name']: p for p in ledger}
    states = {p['instance_name']: classify_state(current_data.get(p['instance_name'])) for p in ledger}
    active_names = [n for n, s in states.items() if s == 'ACTIVE']
    line_active_ratio = len(active_names) / max(len(ledger), 1)
    line_idle = line_active_ratio < CONFIG['line_idle_active_ratio']

    # 组级活跃度（按辊道计：层流辊道任一电机非 INVALID 即视为在役——跳闸电机本身是常量态，
    # 若只数 ACTIVE 会在多辊道跳闸时把组误判为空闲，反而抑制掉最需要的跳闸检测；卷取机逐点）
    group_rollers = {}
    for p in ledger:
        g = p['GDMC']
        group_rollers.setdefault(g, {})
        rk = p['roller_key']
        group_rollers[g][rk] = group_rollers[g].get(rk, False) or states[p['instance_name']] != 'INVALID'
    group_peer_enabled = {}
    for g, rollers in group_rollers.items():
        ratio = sum(rollers.values()) / max(len(rollers), 1)
        group_peer_enabled[g] = (not line_idle) and ratio >= CONFIG['group_idle_active_ratio']

    # 同辊道 peer 分组（仅层流）
    roller_points = {}
    for p in ledger:
        if p['kind'] == 'laminar':
            roller_points.setdefault(p['roller_key'], []).append(p['instance_name'])

    all_results = {}
    for p in ledger:
        name = p['instance_name']
        df = current_data.get(name)
        if df is None:
            df = pd.DataFrame({'current': []}, index=pd.DatetimeIndex([]))
        peer_median = None
        if p['kind'] == 'laminar':
            # peer 参考只取运行中（ACTIVE）的其余电机：已停转的常量态电机会拉低中位数，
            # 导致多电机跳闸时 peer 基准失真而漏报
            peers = [current_data[n] for n in roller_points.get(p['roller_key'], [])
                     if n != name and states.get(n) == 'ACTIVE' and n in current_data and not current_data[n].empty]
            peer_median = _aligned_peer_median(df, peers)
        enabled = group_peer_enabled.get(p['GDMC'], False)
        try:
            ht = thresholds.get(name) if thresholds else None
            all_results[name] = detect_point(name, df, p, peer_median, store, enabled, high_threshold=ht)
        except Exception as e:
            logger.error(f'检测 {name} 出错: {e}')
            all_results[name] = []

    # R8 停机序列回溯抑制：跳闸/停转候选告警结束后若全线快速降载，判定为停机序列而非独立故障
    # 新判据（避免原固定 70% 高于正常活跃比导致抑制常开）：
    #   告警前参照活跃比(pre_ref) - 告警后最小值 >= shutdown_ratio_drop
    #   且 告警后最小值 <= shutdown_line_ratio_floor
    shutdown_suppressed = 0
    if CONFIG['shutdown_suppress_enabled'] and current_data:
        frames = []
        for _n, _df in current_data.items():
            if _df is None or _df.empty:
                continue
            frames.append((_df['current'] > CONFIG['shutdown_active_current']).astype(float).rename(_n))
        if frames:
            act = pd.concat(frames, axis=1)
            ratio = (act.sum(axis=1) / act.notna().sum(axis=1)).sort_index()
            la = datetime.timedelta(seconds=CONFIG['shutdown_lookahead_seconds'])
            pre_win = datetime.timedelta(seconds=CONFIG.get('shutdown_pre_seconds', 120))
            drop_thr = float(CONFIG.get('shutdown_ratio_drop', 0.25))
            floor_thr = float(CONFIG.get('shutdown_line_ratio_floor', 0.35))
            for _n, alerts in all_results.items():
                kept = []
                for a in alerts:
                    if a['alert_type'] in ('跳闸报警', '严重跳闸报警', '停转候选'):
                        pre = ratio[(ratio.index <= a['start_time']) & (ratio.index > a['start_time'] - pre_win)]
                        pre_ref = float(pre.median()) if len(pre) else float('nan')
                        seg = ratio[(ratio.index > a['end_time']) & (ratio.index <= a['end_time'] + la)]
                        if len(seg) and np.isfinite(pre_ref):
                            post_min = float(seg.min())
                            if (pre_ref - post_min) >= drop_thr and post_min <= floor_thr:
                                shutdown_suppressed += 1
                                logger.info(f"R8 停机序列抑制: {_n} [{a['alert_type']}] 告警后活跃最低 {post_min:.0%}，"
                                            f"较告警前 {pre_ref:.0%} 下降 {pre_ref - post_min:.0%}（≥{drop_thr:.0%} 且 ≤{floor_thr:.0%}）")
                                continue
                    kept.append(a)
                all_results[_n] = kept

    # R5 共性问题：同组同类报警点位 ≥60% 且 ≥5（卷取机组 ≥3）→ 合并为一条
    common_issues = []
    groups = {}
    for p in ledger:
        groups.setdefault(p['GDMC'], []).append(p)
    for g, points in groups.items():
        min_pts = CONFIG['common_min_points_coiler'] if g.startswith('2150JQ') else CONFIG['common_min_points']
        by_type = {}
        for p in points:
            for a in all_results.get(p['instance_name'], []):
                by_type.setdefault(a['alert_type'], []).append((p['instance_name'], a))
        for atype, items in by_type.items():
            names = sorted({n for n, _ in items})
            if len(names) >= max(min_pts, int(np.ceil(CONFIG['common_ratio'] * len(points)))):
                st = min(a['start_time'] for _, a in items)
                en = max(a['end_time'] for _, a in items)
                common_issues.append({
                    'group': g, 'issue_type': atype, 'affected_points': names,
                    'affected_count': len(names), 'affected_ratio': len(names) / len(points),
                    'start_time': st, 'end_time': en, 'duration': (en - st).total_seconds(),
                })

    # 跨类型抑制：同一事件只保留最高优先级（时间重叠时）；停转候选为 info 级补充信息，不参与抑制
    suppressed = 0
    for name, alerts in all_results.items():
        if len(alerts) <= 1:
            continue
        kept = []
        for alert in sorted(alerts, key=lambda a: ALERT_PRIORITY.get(a['alert_type'], 0), reverse=True):
            if alert['alert_type'] == '停转候选':
                kept.append(alert)
                continue
            pri = ALERT_PRIORITY.get(alert['alert_type'], 0)
            covered = any(k['alert_type'] != '停转候选'
                          and ALERT_PRIORITY.get(k['alert_type'], 0) > pri
                          and alert['start_time'] <= k['end_time'] and alert['end_time'] >= k['start_time']
                          for k in kept)
            if covered:
                suppressed += 1
            else:
                kept.append(alert)
        all_results[name] = kept

    info = {'line_active_ratio': line_active_ratio, 'line_idle': line_idle,
            'states': states, 'suppressed': suppressed, 'shutdown_suppressed': shutdown_suppressed,
            'group_peer_enabled': group_peer_enabled}
    return all_results, common_issues, info


# ==================== 数据库（独立表 roller_alerts_2150） ====================

class DBConnector2150:
    """2150 专用连接器：只操作 roller_alerts_2150，绝不触碰 roller_alerts"""

    def __init__(self, db_config, table=None):
        self.config = db_config
        self.table = table or CONFIG['alert_table']
        if self.table != 'roller_alerts_2150':
            raise ValueError(f'2150 引擎只允许写入独立表，拒绝: {self.table}')
        self.connection = None

    def connect(self):
        try:
            self.connection = pymysql.connect(
                host=self.config['host'], port=self.config['port'],
                user=self.config['user'], password=self.config['password'],
                database=self.config['database'], charset=self.config.get('charset', 'utf8mb4'),
                connect_timeout=30, read_timeout=120, write_timeout=120)
            self.ensure_table()
            logger.info(f'数据库连接成功（2150 独立表 {self.table}）')
        except Exception as e:
            logger.error(f'数据库连接失败: {e}')
            self.connection = None

    def ensure_table(self):
        """首次运行自动建独立表（IF NOT EXISTS，不影响任何现有表）"""
        cursor = self.connection.cursor()
        cursor.execute(
            f'CREATE TABLE IF NOT EXISTS {self.table} ('
            'id INT AUTO_INCREMENT PRIMARY KEY, '
            'instance_name VARCHAR(64) NOT NULL, '
            'alert_type VARCHAR(64) NOT NULL, '
            'alert_time DATETIME NOT NULL, '
            'start_time DATETIME NOT NULL, '
            'end_time DATETIME NOT NULL, '
            'duration DOUBLE NOT NULL DEFAULT 0, '
            'description TEXT, '
            "status VARCHAR(16) DEFAULT NULL, "
            'INDEX idx_inst_type (instance_name, alert_type), '
            'INDEX idx_alert_time (alert_time)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4')
        self.connection.commit()

    def ensure_connected(self):
        if self.connection is None:
            self.connect()
            return
        try:
            self.connection.ping(reconnect=True)
        except Exception:
            logger.warning('数据库连接断开，正在重连...')
            self.connect()

    def insert_alert(self, instance_name, alert_type, alert_time, start_time, end_time, duration, description):
        self.ensure_connected()
        if not self.connection:
            return None
        try:
            cursor = self.connection.cursor()
            cursor.execute(
                f'INSERT INTO {self.table} (instance_name, alert_type, alert_time, start_time, end_time, duration, description) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s)',
                (instance_name, alert_type, alert_time, start_time, end_time, duration, description))
            self.connection.commit()
            return cursor.lastrowid
        except Exception as e:
            logger.error(f'插入告警失败: {e}')
            try:
                self.connection.rollback()
            except Exception:
                self.connect()
            return None

    def check_recent_alert(self, instance_name, alert_type, minutes=None):
        minutes = minutes or CONFIG['db_dedup_minutes']
        self.ensure_connected()
        if not self.connection:
            return True
        try:
            cursor = self.connection.cursor()
            cursor.execute(
                f'SELECT id FROM {self.table} WHERE instance_name = %s AND alert_type = %s '
                'AND alert_time > DATE_SUB(NOW(), INTERVAL %s MINUTE) LIMIT 1',
                (instance_name, alert_type, minutes))
            return cursor.fetchone() is not None
        except Exception as e:
            logger.warning(f'检查近期告警失败: {e}')
            return True

    def find_overlapping_alert(self, instance_name, alert_type, start_time, end_time, max_gap=None):
        max_gap = max_gap or CONFIG['merge_gap_seconds']
        self.ensure_connected()
        if not self.connection:
            return None
        try:
            cursor = self.connection.cursor(pymysql.cursors.DictCursor)
            cursor.execute(
                f'SELECT id, start_time, end_time, duration FROM {self.table} '
                'WHERE instance_name = %s AND alert_type = %s '
                'AND end_time >= %s - INTERVAL %s SECOND '
                'AND start_time <= %s + INTERVAL %s SECOND '
                'ORDER BY duration DESC LIMIT 1',
                (instance_name, alert_type, start_time, max_gap, end_time, max_gap))
            return cursor.fetchone()
        except Exception as e:
            logger.warning(f'查找重叠告警失败: {e}')
            return None

    def merge_alert(self, alert_id, new_start, new_end, new_duration, new_description):
        self.ensure_connected()
        if not self.connection:
            return False
        try:
            cursor = self.connection.cursor()
            cursor.execute(
                f'UPDATE {self.table} SET start_time = LEAST(start_time, %s), '
                'end_time = GREATEST(end_time, %s), duration = %s, description = %s WHERE id = %s',
                (new_start, new_end, new_duration, new_description, alert_id))
            self.connection.commit()
            return cursor.rowcount >= 0
        except Exception as e:
            logger.warning(f'合并告警失败: {e}')
            return False

    def find_exact_alert(self, instance_name, alert_type, start_time, end_time):
        self.ensure_connected()
        if not self.connection:
            return False
        try:
            cursor = self.connection.cursor()
            cursor.execute(
                f'SELECT id FROM {self.table} WHERE instance_name = %s AND alert_type = %s '
                'AND ABS(TIMESTAMPDIFF(SECOND, start_time, %s)) <= 2 '
                'AND ABS(TIMESTAMPDIFF(SECOND, end_time, %s)) <= 2 LIMIT 1',
                (instance_name, alert_type, start_time, end_time))
            return cursor.fetchone() is not None
        except Exception as e:
            logger.warning(f'精确去重检查失败: {e}')
            return False

    def close(self):
        if self.connection:
            try:
                self.connection.close()
            except Exception:
                pass
            self.connection = None


def build_description(name, alert, desc_map):
    """[2150-v1] 中文描述 + 类型 + 关键量 + 持续时间"""
    label = desc_map.get(str(alert.get('attr_id', '')), '') or name
    detail = alert.get('detail', '')
    dur = alert.get('duration', 0)
    extra = ''
    if alert.get('slope') is not None:
        extra = f"，斜率{alert['slope']:.4f}A/s"
        if alert.get('baseline') is not None:
            extra += f"，基准{alert['baseline']:.2f}A"
    return f"[{CONFIG['detector_version']}] {label} 检测到{alert['alert_type']}，{detail}{extra}，持续 {dur:.1f} 秒"


def write_alerts(db, all_results, common_issues, ledger, desc_map):
    """去重/合并/精确去重后写入独立表；共性问题合并为一条（instance_name=组名）"""
    attr_by_name = {p['instance_name']: p['attr_id'] for p in ledger}
    group_by_name = {p['instance_name']: p['GDMC'] for p in ledger}
    inserted = merged = common_written = common_skipped = 0
    for ci in common_issues:
        names = '、'.join(desc_map.get(str(attr_by_name.get(n, '')), n) for n in ci['affected_points'][:10])
        more = f" 等{ci['affected_count']}个点位" if ci['affected_count'] > 10 else ''
        desc = (f"[{CONFIG['detector_version']}] {ci['group']} 共性问题:{ci['issue_type']}，"
                f"影响 {ci['affected_count']} 个点位（{ci['affected_ratio']:.0%}）：{names}{more}，"
                f"持续 {ci['duration']:.1f} 秒")
        if db.check_recent_alert(ci['group'], f"共性问题:{ci['issue_type']}"):
            continue
        if db.insert_alert(ci['group'], f"共性问题:{ci['issue_type']}", ci['start_time'],
                           ci['start_time'], ci['end_time'], ci['duration'], desc):
            common_written += 1
    for name, alerts in all_results.items():
        for alert in alerts:
            alert['attr_id'] = attr_by_name.get(name, '')
            if any(alert['alert_type'] == ci['issue_type'] and alert['start_time'] <= ci['end_time']
                   and alert['end_time'] >= ci['start_time'] and ci['group'] == group_by_name.get(name, '')
                   for ci in common_issues):
                common_skipped += 1
                continue
            desc = build_description(name, alert, desc_map)
            existing = db.find_overlapping_alert(name, alert['alert_type'], alert['start_time'], alert['end_time'])
            if existing:
                m_start = min(existing['start_time'], alert['start_time'])
                m_end = max(existing['end_time'], alert['end_time'])
                m_dur = (m_end - m_start).total_seconds()
                # 合并后的描述必须用合并后的时长，避免 duration=662s 而描述仍写"持续121秒"
                merged_alert = dict(alert)
                merged_alert['start_time'] = m_start
                merged_alert['end_time'] = m_end
                merged_alert['duration'] = m_dur
                merged_desc = build_description(name, merged_alert, desc_map)
                if db.merge_alert(existing['id'], m_start, m_end, m_dur, merged_desc):
                    merged += 1
                continue
            if db.find_exact_alert(name, alert['alert_type'], alert['start_time'], alert['end_time']):
                merged += 1
                continue
            if db.insert_alert(name, alert['alert_type'], alert['start_time'],
                               alert['start_time'], alert['end_time'], alert['duration'], desc):
                inserted += 1
    logger.info(f'数据库写入({CONFIG["alert_table"]}): 新增 {inserted}, 合并 {merged}, '
                f'共性 {common_written} 条（跳过个体 {common_skipped}）')
    return inserted, merged


# ==================== 主检测流程 ====================

def run_detection(db_connector=None, end_dt=None, data_override=None, ledger=None, store=None):
    """执行一轮检测。data_override 供单测/回放注入数据；db_connector=None 不写库"""
    try:
        if end_dt is None:
            end_dt = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
        start_dt = end_dt - datetime.timedelta(minutes=CONFIG['window_minutes'])
        start_ts, end_ts = int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)
        logger.info('=' * 60)
        logger.info(f'2150 检测开始 | 窗口: {start_dt:%Y-%m-%d %H:%M:%S} ~ {end_dt:%H:%M:%S} | abs_mode={CONFIG["abs_mode"]}')

        ledger = ledger if ledger is not None else load_ledger()
        if not ledger:
            logger.error('2150 台账为空或不存在，跳过本轮')
            return
        desc_map = load_desc()
        store = store if store is not None else BaselineStore2150()

        # 从 DB 加载每点位高电流绝对阈值（R7）
        thresholds = load_thresholds_from_db(
            db_connector.connection if db_connector else None)
        if thresholds:
            logger.info(f'R7 高电流阈值已加载: {len(thresholds)} 个点位')

        current_data = data_override if data_override is not None else fetch_current_data(ledger, start_ts, end_ts)
        if not current_data:
            logger.warning('未获取到任何数据（含缓存降级），跳过本轮')
            return

        all_results, common_issues, info = detect_all(current_data, ledger, store, thresholds=thresholds)
        store.save()

        n_alerts = sum(len(a) for a in all_results.values())
        state_counts = {s: list(info['states'].values()).count(s) for s in ('ACTIVE', 'CONSTANT', 'INVALID')}
        logger.info(f"状态机: ACTIVE={state_counts['ACTIVE']} CONSTANT={state_counts['CONSTANT']} "
                    f"INVALID={state_counts['INVALID']} | 全线活跃比例 {info['line_active_ratio']:.2%}"
                    f"{'（整线空闲，peer 规则已抑制）' if info['line_idle'] else ''}")
        logger.info(f'本轮告警: {n_alerts} 条 | 共性问题 {len(common_issues)} 个 | 跨类型抑制 {info["suppressed"]} 条 | 停机序列抑制 {info.get("shutdown_suppressed", 0)} 条')
        for ci in common_issues:
            logger.info(f"共性问题: {ci['group']} [{ci['issue_type']}] 影响 {ci['affected_count']} 点")

        if db_connector:
            write_alerts(db_connector, all_results, common_issues, ledger, desc_map)
        return all_results, common_issues, info
    except Exception as e:
        logger.error(f'2150 检测运行出错: {e}')
        import traceback
        logger.error(traceback.format_exc())
        return None


# ==================== 常驻主循环（优雅退出 + 错峰启动） ====================

_shutdown_event = threading.Event()


def _signal_handler(signum, frame):
    logger.info(f'收到 {signal.Signals(signum).name}，准备优雅退出...')
    _shutdown_event.set()


def main():
    parser = argparse.ArgumentParser(description='2150 独立异常检测引擎')
    parser.add_argument('--once', action='store_true', help='只执行一轮后退出（调试用）')
    args = parser.parse_args()

    logger.info('=' * 60)
    logger.info(f'启动 2150 独立检测引擎 [{CONFIG["detector_version"]}]（与 ESP 完全隔离）')
    logger.info(f'周期 {CONFIG["interval_seconds"]}s | 窗口 {CONFIG["window_minutes"]}min | '
                f'独立表 {CONFIG["alert_table"]} | 基准 {CONFIG["baseline_persist_file"]}')
    logger.info(f'abs_mode={CONFIG["abs_mode"]}（False=负值/0常量按未上传空闲态）')
    logger.info('=' * 60)

    db_config = {
        'host': os.environ.get('ESP_DB_HOST', '10.51.190.70'),
        'port': int(os.environ.get('ESP_DB_PORT', '3306')),
        'user': os.environ.get('ESP_DB_USER', 'test'),
        'password': os.environ.get('ESP_DB_PASSWORD', ''),
        'database': os.environ.get('ESP_DB_NAME', 'laminar_rt_db'),
        'charset': 'utf8mb4',
    }
    if not db_config['password']:
        logger.warning('未设置 ESP_DB_PASSWORD 环境变量，使用空密码连接数据库')
    db = DBConnector2150(db_config)
    db.connect()

    if CONFIG['graceful_shutdown']:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _signal_handler)
            except (ValueError, OSError):
                pass

    if args.once:
        run_detection(db)
        db.close()
        return

    delay = CONFIG['start_delay_seconds']
    logger.info(f'启动延迟 {delay}s（与 ESP 检测周期错峰）')
    if _shutdown_event.wait(timeout=delay):
        db.close()
        return
    while not _shutdown_event.is_set():
        try:
            run_detection(db)
        except Exception as e:
            logger.error(f'检测执行出错: {e}')
        if _shutdown_event.is_set():
            break
        _shutdown_event.wait(timeout=CONFIG['interval_seconds'])
    db.close()
    logger.info('2150 检测服务已停止')


if __name__ == '__main__':
    main()