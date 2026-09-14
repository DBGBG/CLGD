"""
综合异常检测 v5（自适应基准值 + 趋势预警 + 状态聚类 + 自编码器 + 数据库持久化）
基于 v3 架构，核心改进：将固定阈值预警升级为"辊道个体基准值 + 持续趋势"双重条件自适应预警

核心改进（相对v3）：
1. 自适应基准值计算：为每个辊道基于当前窗口内稳态运行段计算电流基准值（中位数）
   - 稳态条件：转速>30rpm、电流∈[2.0,8.0]A、局部斜率<0.01A/s
   - 回退机制：稳态样本不足时使用全部非空载数据的中位数
2. 替换 Section 9.5 固定6A卡阻预警 → 基准值偏差+短窗口趋势上升
3. 替换 Section 11 固定3.5A趋势报警 → 基准值偏差+长窗口线性回归趋势
4. 优势：自动适配各辊道个体差异、适应换规格等工况变化、降低固定阈值的漏报和误报

检测流程（与v3兼容）：
  IQR粗筛 → 残差+波动率(向量化) → 0值/高值(分级) → 孤立森林复核 → 自编码器补充
  → 时间上下文约束 → 状态聚类 → 共性问题分析 → 自适应基准预警 → 数据库持久化
"""
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use('Agg')
from sklearn.ensemble import IsolationForest
from sklearn.cluster import KMeans
from scipy import stats as scipy_stats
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
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import torch
    import torch.nn as nn
    import torch.optim as optim
    HAS_PYTORCH = True
except ImportError:
    HAS_PYTORCH = False

# ==================== 可配置阈值 ====================
CONFIG = {
    # IQR 异常检测
    'iqr_factor': 3.0,
    # 残差检测
    'residual_window': 20,
    'residual_percentile': 95,
    # 波动率检测
    'volatility_window': 5,
    'volatility_percentile': 95,
    # 0值异常
    'zero_threshold': 1.0,
    'zero_min_duration': 3,
    'zero_max_duration': None,
    'zero_severe_duration': 600,
    # 跳闸报警（基于组内平均值）
    'trip_group_avg_threshold': 3.0,
    'trip_self_threshold': 0.7,
    'trip_min_duration': 3,
    # 高值异常（卡阻辅助）
    'high_threshold': 9.0,
    'high_min_duration': 3,
    # 卡阻报警（基于组内平均值）
    'block_relative_threshold': 1.30,
    'block_diff_threshold': 5.0,
    'block_min_duration': 3,
    # 趋势报警（v5: 基于基准值的自适应参数）
    'trend_min_duration': 60,
    'trend_threshold_slope': 0.002,
    'trend_threshold_diff': 0.5,
    'trend_min_current': 3.5,
    'trend_max_current': 15.0,
    # 孤立森林
    'if_n_estimators': 100,
    'if_percentile': 80,
    # 时间上下文约束
    'context_k': 4,
    # 共性问题
    'common_ratio': 0.6,
    'common_time_diff': 300,
    'common_min_rollers': 5,   # 绝对数量阈值：>=5个辊道同时同类告警即视为共性问题（不受停机辊道分母影响）
    # 停棍状态
    'stop_state_ratio': 0.5,
    'stop_state_current': 1.5,
    'stop_state_low_ratio': 0.8,
    # 自编码器
    'ae_enabled': True,
    'ae_epochs': 20,
    'ae_percentile': 95,
    # 数据库
    'db_dedup_minutes': 5,
    # 检测周期
    'interval_seconds': 300,
    'window_minutes': 5,
    # === v5 自适应基准值参数 ===
    'baseline_min_current_fallback': 2.0,  # 全局兜底：稳态最小电流(A)
    'baseline_max_current_fallback': 8.0,  # 全局兜底：稳态最大电流(A)
    'baseline_stable_slope': 0.01,         # 稳态判定最大斜率(A/s)
    'baseline_slope_window': 5,            # 斜率计算滑动窗口(秒)
    'baseline_min_samples': 30,            # 最少稳态样本数，不足则回退
    'baseline_min_sigma': 0.1,             # σ下限(A)，防止σ过小导致误报
    # v5 预警触发条件：current > baseline + k * σ（个体化标准差倍数）
    'warning_sigma_multiplier': 3.0,       # k倍标准差触发预警
    'warning_sigma_fallback': 2.0,         # 基准不可用时的兜底k倍数
    'warning_min_duration': 15,            # 预警最小持续秒数（15s过滤瞬态尖峰）
    'warning_trend_slope': 0.005,          # 预警趋势斜率阈值(A/s)（0.005只报明显上升）
    # === v5 卡阻预警线性度检验参数 ===
    'warning_analysis_window': 30,        # 趋势分析窗口(秒)，必须足够长以区分尖峰和线性上升
    'warning_min_r2': 0.70,               # 最小R²（线性拟合度），越高越线性
    'warning_min_monotonicity': 0.65,     # 最小单调性比率（65%以上的步进为上升）
    'warning_min_rise': 0.5,              # 窗口内最小电流升幅(A)，过滤微小波动
    # === v5 基准值持久化参数 ===
    'baseline_persist_file': 'roller_baselines.json',  # 持久化文件路径
    'baseline_ema_alpha_base': 0.7,        # 历史权重基数（EMA）
    'baseline_ema_max_samples': 1000,      # 达到最大历史权重的累计样本数
}

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('comprehensive_detection_v5.log', encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)

# ==================== 数据加载 ====================

def load_current_data_from_api(csv_path, start_time, end_time, clean_outliers=False):
    """加载电流数据（跳过转速点位ZS）"""
    try:
        logger.info(f'从CSV文件加载设备列表: {csv_path}')
        if not os.path.exists(csv_path):
            logger.error(f"CSV文件不存在: {csv_path}")
            return {}
        device_map = {}
        attr_ids = []
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                instance_name = row.get('instance_name')
                attr_id = row.get('attr_id')
                gdmc = row.get('GDMC', '')
                if instance_name and attr_id and not gdmc.endswith('ZS'):
                    device_map[attr_id] = instance_name
                    attr_ids.append(int(attr_id))
        if not attr_ids:
            logger.error("CSV文件中没有找到有效的设备信息")
            return {}
        logger.info(f'读取到 {len(attr_ids)} 个点位ID')
        api_url = "https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/queryByAttrIdsForMap?appKey=240622160158015900001"
        payload = {"map": {str(aid): None for aid in attr_ids}, "startTime": str(start_time), "endTime": str(end_time)}
        logger.info(f'从API获取数据，时间范围: {start_time} - {end_time}')
        response = requests.post(api_url, json=payload, timeout=60)
        if response.status_code != 200:
            logger.error(f"API请求失败: {response.status_code}")
            return {}
        data = response.json()
        if str(data.get('code')) != "0":
            logger.error(f"API错误: {data.get('message')}")
            return {}
        sensor_data = data.get('data', {})
        total_records = sum(len(v) for v in sensor_data.values() if isinstance(v, list))
        logger.info(f"成功获取 {len(sensor_data)} 个点位，{total_records} 条记录")
        all_data = []
        for attr_id, values in sensor_data.items():
            instance_name = device_map.get(attr_id) or device_map.get(int(attr_id) if attr_id.isdigit() else attr_id)
            if not instance_name:
                continue
            if not isinstance(values, list) or len(values) == 0:
                continue
            n = len(values)
            start_ts = int(start_time)
            end_ts = int(end_time)
            for i, val in enumerate(values):
                try:
                    if val is None:
                        continue
                    ts = start_ts + (end_ts - start_ts) * i / max(n - 1, 1)
                    time_dt = pd.to_datetime(ts / 1000, unit='s') + datetime.timedelta(hours=8)
                    current_float = float(val)
                    all_data.append({'instance_name': instance_name, 'time': time_dt, 'current': current_float})
                except Exception as e:
                    logger.warning(f"处理数据时出错: {e}")
        if not all_data:
            logger.warning("在时间范围内没有数据")
            return {}
        df = pd.DataFrame(all_data)
        df['current'] = pd.to_numeric(df['current'], errors='coerce')
        df = df.dropna(subset=['current'])
        if len(df) == 0:
            logger.warning("没有有效的电流数据")
            return {}
        roller_data = {}
        for instance_name in df['instance_name'].unique():
            roller_df = df[df['instance_name'] == instance_name].set_index('time').sort_index()
            if 'current' in roller_df.columns:
                roller_df['current'] = pd.to_numeric(roller_df['current'], errors='coerce')
                roller_df = roller_df.dropna(subset=['current'])
                if not roller_df.empty:
                    current_series = roller_df['current']
                    roller_df_resampled = current_series.resample('1s').mean().to_frame()
                    if clean_outliers:
                        Q1, Q3 = roller_df_resampled['current'].quantile(0.25), roller_df_resampled['current'].quantile(0.75)
                        IQR = Q3 - Q1
                        roller_df_resampled = roller_df_resampled[(roller_df_resampled['current'] >= Q1 - 3 * IQR) & (roller_df_resampled['current'] <= Q3 + 3 * IQR)]
                    roller_data[instance_name] = roller_df_resampled
        logger.info(f'成功加载 {len(roller_data)} 个辊道的数据')
        return roller_data
    except Exception as e:
        logger.error(f"数据加载失败: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return {}

def load_speed_data_from_api(csv_path, start_time, end_time):
    """加载转速数据（组级，GDMC以ZS结尾的点位）"""
    try:
        logger.info(f'从CSV文件加载转速点位: {csv_path}')
        if not os.path.exists(csv_path):
            logger.error(f"CSV文件不存在: {csv_path}")
            return {}
        speed_map = {}
        attr_ids = []
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                instance_name = row.get('instance_name')
                attr_id = row.get('attr_id')
                gdmc = row.get('GDMC', '')
                if instance_name and attr_id and gdmc.endswith('ZS'):
                    group_name = gdmc[:-2] if len(gdmc) > 2 else gdmc
                    speed_map[int(attr_id)] = {'instance_name': instance_name, 'group_name': group_name}
                    attr_ids.append(int(attr_id))
        if not attr_ids:
            logger.warning("CSV文件中未找到转速点位（GDMC以ZS结尾且attr_id不为空）")
            return {}
        logger.info(f'读取到 {len(attr_ids)} 个转速点位: {list(speed_map.keys())}')
        api_url = "https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/queryByAttrIdsForMap?appKey=240622160158015900001"
        payload = {"map": {str(aid): None for aid in attr_ids}, "startTime": str(start_time), "endTime": str(end_time)}
        response = requests.post(api_url, json=payload, timeout=60)
        if response.status_code != 200:
            logger.error(f"API请求失败: {response.status_code}")
            return {}
        data = response.json()
        if str(data.get('code')) != "0":
            logger.error(f"API错误: {data.get('message')}")
            return {}
        sensor_data = data.get('data', {})
        total_records = sum(len(v) for v in sensor_data.values() if isinstance(v, list))
        logger.info(f"成功获取 {len(sensor_data)} 个转速点位，{total_records} 条记录")
        speed_data = {}
        for attr_id_str, values in sensor_data.items():
            attr_id = int(attr_id_str) if attr_id_str.isdigit() else attr_id_str
            info = speed_map.get(attr_id) or speed_map.get(int(attr_id_str) if attr_id_str.isdigit() else attr_id_str)
            if not info:
                continue
            group_name = info['group_name']
            if not isinstance(values, list) or len(values) == 0:
                continue
            all_data = []
            n = len(values)
            start_ts = int(start_time)
            end_ts = int(end_time)
            for i, val in enumerate(values):
                try:
                    if val is None:
                        continue
                    ts = start_ts + (end_ts - start_ts) * i / max(n - 1, 1)
                    time_dt = pd.to_datetime(ts / 1000, unit='s') + datetime.timedelta(hours=8)
                    speed_float = float(val)
                    all_data.append({'time': time_dt, 'speed': speed_float})
                except Exception as e:
                    logger.warning(f"处理转速数据时出错: {e}")
            if all_data:
                df = pd.DataFrame(all_data)
                df = df.set_index('time').sort_index()
                df['speed'] = pd.to_numeric(df['speed'], errors='coerce')
                df = df.dropna(subset=['speed'])
                if not df.empty:
                    speed_data[group_name] = df
                    logger.info(f"组 {group_name} 转速数据点数: {len(df)}, 均值: {df['speed'].mean():.2f}")
        logger.info(f'成功加载 {len(speed_data)} 个组的转速数据')
        return speed_data
    except Exception as e:
        logger.error(f"转速数据加载失败: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return {}

# ==================== 向量化检测函数 ====================

def detect_anomalies_iqr(data, factor=None):
    """使用 IQR 方法检测异常"""
    factor = factor or CONFIG['iqr_factor']
    Q1, Q3 = np.percentile(data, 25), np.percentile(data, 75)
    IQR = Q3 - Q1
    lower_bound, upper_bound = Q1 - factor * IQR, Q3 + factor * IQR
    return (data < lower_bound) | (data > upper_bound), lower_bound, upper_bound

def detect_anomalies_residual(data, window_size=None, percentile=None):
    """使用移动窗口残差检测异常（向量化版本）"""
    window_size = window_size or CONFIG['residual_window']
    percentile = percentile or CONFIG['residual_percentile']
    n = len(data)
    cumsum = np.concatenate([[0], np.cumsum(data)])
    starts = np.maximum(0, np.arange(n) - window_size // 2)
    ends = np.minimum(n, np.arange(n) + window_size // 2 + 1)
    window_sums = cumsum[ends] - cumsum[starts]
    window_counts = ends - starts
    means = window_sums / window_counts
    residuals = np.abs(data - means)
    threshold = np.percentile(residuals, percentile)
    return residuals > threshold, residuals, threshold

def detect_anomalies_volatility(data, window_size=None, percentile=None):
    """使用局部窗口波动率检测异常（向量化版本）"""
    window_size = window_size or CONFIG['volatility_window']
    percentile = percentile or CONFIG['volatility_percentile']
    n = len(data)
    cumsum = np.concatenate([[0], np.cumsum(data)])
    cumsum2 = np.concatenate([[0], np.cumsum(data ** 2)])
    starts = np.maximum(0, np.arange(n) - window_size // 2)
    ends = np.minimum(n, np.arange(n) + window_size // 2 + 1)
    counts = ends - starts
    sums = cumsum[ends] - cumsum[starts]
    sum2s = cumsum2[ends] - cumsum2[starts]
    means = sums / counts
    variances = np.maximum(0, sum2s / counts - means ** 2)
    volatilities = np.sqrt(variances)
    volatilities[counts <= 1] = 0
    threshold = np.percentile(volatilities, percentile)
    return volatilities > threshold, volatilities, threshold

def detect_anomalies_zero(data, zero_threshold=None, min_duration=None, max_duration=None):
    """检测数据降至0的异常"""
    zero_threshold = zero_threshold or CONFIG['zero_threshold']
    min_duration = min_duration or CONFIG['zero_min_duration']
    max_duration = max_duration or CONFIG['zero_max_duration']
    anomalies = np.zeros(len(data), dtype=bool)
    zero_points = data < zero_threshold
    i = 0
    while i < len(zero_points):
        if zero_points[i]:
            j = i
            while j < len(zero_points) and zero_points[j]:
                j += 1
            duration = j - i
            if duration >= min_duration:
                if max_duration is None or duration <= max_duration:
                    anomalies[i:j] = True
                elif max_duration is not None and duration > max_duration:
                    anomalies[i:j] = True
            i = j
        else:
            i += 1
    return anomalies

def apply_time_context_constraint(anomalies, k=None):
    """应用时间上下文约束"""
    k = k or CONFIG['context_k']
    constrained_anomalies = np.copy(anomalies)
    n = len(anomalies)
    for i in range(n):
        if anomalies[i]:
            start, end = max(0, i - k + 1), min(n, i + k)
            if sum(anomalies[start:end]) < k:
                constrained_anomalies[i] = False
    return constrained_anomalies

# ==================== 自编码器（PyTorch 轻量级） ====================

if HAS_PYTORCH:
    class RollerAutoencoder(nn.Module):
        def __init__(self, input_dim):
            super().__init__()
            mid = max(input_dim // 4, 16)
            self.encoder = nn.Sequential(nn.Linear(input_dim, mid), nn.ReLU(), nn.Linear(mid, mid // 2), nn.ReLU())
            self.decoder = nn.Sequential(nn.Linear(mid // 2, mid), nn.ReLU(), nn.Linear(mid, input_dim))
        def forward(self, x):
            return self.decoder(self.encoder(x))

def autoencoder_detect(current_values, epochs=None, percentile=None):
    """自编码器异常检测，返回异常布尔数组和MSE分数"""
    if not HAS_PYTORCH or not CONFIG['ae_enabled']:
        return np.zeros(len(current_values), dtype=bool), np.zeros(len(current_values))
    epochs = epochs or CONFIG['ae_epochs']
    percentile_val = percentile or CONFIG['ae_percentile']
    window_size = 30
    step = 10
    n = len(current_values)
    windows = []
    for i in range(0, n - window_size + 1, step):
        windows.append(current_values[i:i + window_size])
    if len(windows) < 5:
        return np.zeros(n, dtype=bool), np.zeros(n)
    X = np.array(windows, dtype=np.float32)
    x_min, x_max = X.min(), X.max()
    if x_max - x_min < 1e-6:
        return np.zeros(n, dtype=bool), np.zeros(n)
    X_norm = (X - x_min) / (x_max - x_min + 1e-8)
    model = RollerAutoencoder(window_size)
    optimizer = optim.Adam(model.parameters(), lr=0.001)
    criterion = nn.MSELoss()
    X_tensor = torch.tensor(X_norm)
    model.train()
    for _ in range(epochs):
        pred = model(X_tensor)
        loss = criterion(pred, X_tensor)
        optimizer.zero_grad()
        loss.backward()
        optimizer.step()
    model.eval()
    with torch.no_grad():
        pred = model(X_tensor)
        mse_per_window = torch.mean((pred - X_tensor) ** 2, dim=1).numpy()
    threshold = np.percentile(mse_per_window, percentile_val)
    point_mse = np.zeros(n)
    point_count = np.zeros(n)
    for idx, i in enumerate(range(0, n - window_size + 1, step)):
        point_mse[i:i + window_size] += mse_per_window[idx]
        point_count[i:i + window_size] += 1
    point_count[point_count == 0] = 1
    point_mse /= point_count
    point_threshold = np.percentile(point_mse[point_mse > 0], percentile_val) if np.any(point_mse > 0) else threshold
    return point_mse > point_threshold, point_mse

# ==================== 运行状态聚类 ====================

class StateExtractor:
    """基于 KMeans 的运行状态识别"""
    def __init__(self, roller_data, interval=60):
        self.roller_data = roller_data
        self.interval = interval
        self.states = None
        self.kmeans = None

    def extract_features(self):
        features = []
        labels = []
        for instance_name, df in self.roller_data.items():
            values = df['current'].values
            if len(values) < self.interval:
                continue
            for i in range(0, len(values) - self.interval + 1, self.interval):
                segment = values[i:i + self.interval]
                feat = [
                    np.mean(segment), np.std(segment),
                    np.percentile(segment, 10), np.percentile(segment, 90),
                    np.mean(np.abs(np.diff(segment))),
                ]
                features.append(feat)
                labels.append(instance_name)
        return np.array(features), labels

    def classify_states(self, n_clusters=3):
        features, labels = self.extract_features()
        if len(features) < n_clusters:
            return {'stopped': 0, 'running': 1, 'total': len(features), 'stop_ratio': 0.0}
        self.kmeans = KMeans(n_clusters=n_clusters, random_state=42, n_init=5)
        cluster_labels = self.kmeans.fit_predict(features)
        cluster_means = []
        for c in range(n_clusters):
            mask = cluster_labels == c
            cluster_means.append(np.mean(features[mask, 0]))
        stopped_cluster = np.argmin(cluster_means)
        min_cluster_mean = cluster_means[stopped_cluster]
        stopped_count = 0
        total_count = len(cluster_labels)
        if min_cluster_mean < CONFIG['stop_state_current']:
            stopped_count = int(np.sum(cluster_labels == stopped_cluster))
        stop_ratio = stopped_count / total_count if total_count > 0 else 0
        state_info = {
            'stopped': int(stopped_count), 'running': int(total_count - stopped_count),
            'total': int(total_count), 'stop_ratio': float(stop_ratio),
            'cluster_means': cluster_means, 'min_cluster_mean': float(min_cluster_mean),
            'stopped_cluster_id': int(stopped_cluster),
        }
        logger.info(f'运行状态聚类: 停机段={stopped_count}, 运行段={total_count - stopped_count}, '
                     f'停机比例={stop_ratio:.2f}, 各簇均值={[f"{m:.2f}" for m in cluster_means]}, '
                     f'最低簇均值={min_cluster_mean:.2f}A, 停机阈值={CONFIG["stop_state_current"]}A')
        return state_info

# ==================== v5 基准值持久化存储 ====================

class GlobalBaselineStore:
    """全局基准值持久化存储（线程安全 + 原子写入）

    将所有辊道的基准值参数保存到本地 JSON 文件，跨检测周期增量更新。
    并发写入通过 threading.Lock 保护，文件写入采用 tmp+rename 原子操作。
    """

    def __init__(self, filepath=None):
        self._filepath = filepath or os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            CONFIG.get('baseline_persist_file', 'roller_baselines.json'))
        self._data = {}
        self._lock = threading.Lock()
        self._load()

    def _load(self):
        if os.path.exists(self._filepath):
            try:
                with open(self._filepath, 'r', encoding='utf-8') as f:
                    self._data = json.load(f)
                logger.info(f"基准值持久化: 从 {self._filepath} 加载了 {len(self._data)} 个辊道的历史基准")
            except Exception as e:
                logger.warning(f"基准值文件加载失败，将使用冷启动: {e}")
                self._data = {}
        else:
            logger.info(f"基准值文件不存在({self._filepath})，首次运行将冷启动")

    def save(self):
        """线程安全原子写入：先写临时文件再 rename，防止写入中断导致数据损坏"""
        with self._lock:
            tmp_path = self._filepath + '.tmp'
            try:
                with open(tmp_path, 'w', encoding='utf-8') as f:
                    json.dump(self._data, f, ensure_ascii=False, indent=2)
                if os.path.exists(self._filepath):
                    os.replace(tmp_path, self._filepath)
                else:
                    os.rename(tmp_path, self._filepath)
                logger.info(f"基准值持久化: 已保存 {len(self._data)} 个辊道到 {self._filepath}")
            except Exception as e:
                logger.error(f"基准值保存失败: {e}")
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass

    def get(self, roller_name):
        """获取指定辊道的历史基准值（线程安全）"""
        with self._lock:
            return self._data.get(roller_name)

    def set(self, roller_name, params):
        """更新指定辊道的基准值（线程安全）"""
        with self._lock:
            self._data[roller_name] = params


# ==================== v5 自适应基准值计算器 ====================

class RollerBaselineCalculator:
    """辊道个体自适应基准值计算器（持久化 + 两遍迭代 + EMA增量更新 + σ倍数预警）

    跨检测周期持久化：
      - 从 GlobalBaselineStore 加载历史基准值
      - 当前窗口两遍自适应计算得到 window_baseline / window_σ
      - 使用加权 EMA 将历史与当前融合：new = α*old + (1-α)*current
      - α 随累计样本数增大（冷启动时低、成熟时高），基准值逐步收敛
      - 更新后写回 GlobalBaselineStore

    冷启动：首次运行或无历史数据时，直接用当前窗口计算结果作为初始基准。
    """

    def __init__(self, roller_name=None, baseline_store=None):
        self.roller_name = roller_name
        self._store = baseline_store
        self.baseline = None
        self.std = None
        self.stable_min = None          # 个体化稳态下限(P5)
        self.stable_max = None          # 个体化稳态上限(P95)
        self.warning_threshold = None   # 预警阈值 = baseline + k * σ
        self.used_fallback = False      # 是否使用了回退逻辑
        self.sample_count = 0           # 累计稳态样本数
        self.is_cold_start = True       # 是否冷启动
        self._sigma_mult = CONFIG['warning_sigma_multiplier']
        self._fallback_min = CONFIG['baseline_min_current_fallback']
        self._fallback_max = CONFIG['baseline_max_current_fallback']
        self._stable_slope = CONFIG['baseline_stable_slope']
        self._slope_win = CONFIG['baseline_slope_window']
        self._min_samples = CONFIG['baseline_min_samples']
        self._min_sigma = CONFIG['baseline_min_sigma']
        self._ema_alpha_base = CONFIG.get('baseline_ema_alpha_base', 0.7)
        self._ema_max_samples = CONFIG.get('baseline_ema_max_samples', 1000)
        # 历史基准值（从 store 加载）
        self._hist = None

    def _build_slope_mask(self, current_values):
        """构建局部斜率平缓掩码"""
        n = len(current_values)
        half = self._slope_win // 2
        slopes = np.zeros(n)
        for i in range(half, n - half):
            w = current_values[i - half:i + half + 1]
            if len(w) >= 3:
                slopes[i] = np.polyfit(np.arange(len(w)), w, 1)[0]
        return np.abs(slopes) < self._stable_slope

    def _compute_window_baseline(self, current_values, speed_values):
        """仅计算当前窗口的基准值（不合并历史），结果暂存在实例属性中"""
        n = len(current_values)
        win_baseline = win_std = win_stable_min = win_stable_max = None
        win_samples = 0
        used_fb = False

        if n < self._min_samples:
            return None, None, None, None, 0, False

        slope_mask = self._build_slope_mask(current_values)

        # ====== 第一遍：全局兜底范围粗筛稳态段 ======
        mask1 = np.ones(n, dtype=bool)
        mask1 &= (current_values > self._fallback_min) & (current_values < self._fallback_max)
        if speed_values is not None and len(speed_values) == n:
            mask1 &= speed_values > 30.0
        mask1 &= slope_mask

        stable_count1 = int(np.sum(mask1))
        if stable_count1 >= self._min_samples:
            s1 = current_values[mask1]
            win_stable_min = float(np.percentile(s1, 5))
            win_stable_max = float(np.percentile(s1, 95))

            # ====== 第二遍：个体化范围精筛 ======
            mask2 = np.ones(n, dtype=bool)
            mask2 &= (current_values >= win_stable_min) & (current_values <= win_stable_max)
            if speed_values is not None and len(speed_values) == n:
                mask2 &= speed_values > 30.0
            mask2 &= slope_mask

            stable_count2 = int(np.sum(mask2))
            if stable_count2 >= self._min_samples:
                s2 = current_values[mask2]
                win_baseline = float(np.percentile(s2, 50))
                win_std = float(np.std(s2))
                win_samples = stable_count2
            else:
                win_baseline = float(np.percentile(s1, 50))
                win_std = float(np.std(s1))
                win_samples = stable_count1
        else:
            used_fb = True
            non_idle = current_values[current_values > self._fallback_min]
            if len(non_idle) >= self._min_samples:
                win_baseline = float(np.percentile(non_idle, 50))
                win_std = float(np.std(non_idle))
                win_stable_min = float(np.percentile(non_idle, 5))
                win_stable_max = float(np.percentile(non_idle, 95))
                win_samples = len(non_idle)

        if win_std is not None:
            win_std = max(win_std, self._min_sigma)
        return win_baseline, win_std, win_stable_min, win_stable_max, win_samples, used_fb

    def fit(self, current_values, speed_values=None):
        """完整流程：加载历史 → 计算当前窗口 → EMA融合 → 保存"""
        # 重置输出属性
        self.baseline = self.std = self.stable_min = self.stable_max = None
        self.warning_threshold = None
        self.used_fallback = False
        self.is_cold_start = True
        self.sample_count = 0

        # 1. 加载历史基准值
        if self._store and self.roller_name:
            self._hist = self._store.get(self.roller_name)

        # 2. 计算当前窗口的基准值
        wb, ws, wmin, wmax, wn, wfb = self._compute_window_baseline(current_values, speed_values)

        # 3. 合并历史与当前窗口
        if wb is not None and self._hist is not None:
            # 有历史：EMA 加权融合
            self._merge_with_history(wb, ws, wmin, wmax, wn)
        elif wb is not None:
            # 冷启动：当前窗口结果作为初始基准
            self.baseline = wb
            self.std = ws
            self.stable_min = wmin
            self.stable_max = wmax
            self.sample_count = wn
            self.used_fallback = wfb
            self.is_cold_start = True
            logger.debug(f"{self.roller_name} 冷启动: baseline={wb:.2f}A, σ={ws:.2f}, 样本={wn}")
        else:
            # 当前窗口也无法计算
            if self._hist is not None:
                # 使用历史数据兜底
                self.baseline = self._hist['baseline']
                self.std = self._hist['std']
                self.stable_min = self._hist.get('stable_min')
                self.stable_max = self._hist.get('stable_max')
                self.sample_count = self._hist.get('total_samples', 0)
                self.is_cold_start = False
                logger.debug(f"{self.roller_name} 当前窗口无效，使用历史基准: {self.baseline:.2f}A")
            # else: baseline remains None

        # 4. 计算预警阈值
        if self.baseline is not None and self.std is not None:
            self.warning_threshold = self.baseline + self._sigma_mult * self.std

        # 5. 保存到持久化存储
        if self.baseline is not None and self._store and self.roller_name:
            self._store.set(self.roller_name, {
                'baseline': self.baseline,
                'std': self.std,
                'stable_min': self.stable_min,
                'stable_max': self.stable_max,
                'total_samples': self.sample_count,
                'last_update': datetime.datetime.now().isoformat(),
                'is_cold_start': self.is_cold_start,
            })
        return self

    def _merge_with_history(self, wb, ws, wmin, wmax, wn):
        """将当前窗口基准值与历史基准值进行 EMA 加权融合"""
        h = self._hist
        hb = h['baseline']
        hs = h['std']
        hn = h.get('total_samples', 0)
        hmin = h.get('stable_min')
        hmax = h.get('stable_max')

        # α 随历史样本数增大：α = base * min(hn / max_samples, 1.0)
        alpha = self._ema_alpha_base * min(hn / self._ema_max_samples, 1.0)

        # baseline 加权融合
        self.baseline = self._ema(hb, wb, alpha)

        # σ 使用合并方差公式（更准确）
        total_n = hn + wn
        if total_n > 0:
            pooled_var = (hn * hs**2 + wn * ws**2
                          + hn * (hb - self.baseline)**2
                          + wn * (wb - self.baseline)**2) / total_n
            self.std = max(np.sqrt(pooled_var), self._min_sigma)
        else:
            self.std = max(ws, self._min_sigma)

        # 稳态范围取历史与当前的最小/最大
        self.stable_min = min(hmin, wmin) if hmin is not None else wmin
        self.stable_max = max(hmax, wmax) if hmax is not None else wmax

        self.sample_count = hn + wn
        self.is_cold_start = False

        logger.debug(f"{self.roller_name} EMA融合: old={hb:.2f}A new={wb:.2f}A → "
                     f"merged={self.baseline:.2f}A σ={self.std:.2f} "
                     f"(α={alpha:.2f}, 累计{self.sample_count})")

    def _ema(self, old_val, new_val, alpha):
        """指数移动平均: α*old + (1-α)*new"""
        if old_val is None:
            return new_val
        if new_val is None:
            return old_val
        return alpha * old_val + (1.0 - alpha) * new_val

    def predict(self, current_values):
        """判断电流是否超出基准（基于 σ 倍数），返回 (exceed, deviation, sigma_count)"""
        if self.baseline is None:
            return np.zeros(len(current_values), dtype=bool), np.zeros(len(current_values)), np.zeros(len(current_values))
        deviation = current_values - self.baseline
        sigma_count = deviation / self.std if self.std > 0 else np.zeros(len(current_values))
        exceed = current_values > self.warning_threshold
        return exceed, deviation, sigma_count

# ==================== 完整检测函数 ====================

def full_detection(df, instance_name, speed_avg=None, group_avg_values=None, speed_values=None, baseline_store=None):
    """v5 对单个辊道的5分钟窗口进行完整异常检测（含持久化自适应基准预警）"""
    detection_results = []
    time_index = df.index
    current_values = df['current'].values

    # ===== v5: 计算自适应基准值（含持久化跨周期更新） =====
    baseline_calc = RollerBaselineCalculator(roller_name=instance_name, baseline_store=baseline_store)
    baseline_calc.fit(current_values, speed_values)
    bl = baseline_calc.baseline
    if bl is not None:
        cold_tag = " [冷启动]" if baseline_calc.is_cold_start else ""
        fb_tag = " [全局回退]" if baseline_calc.used_fallback else ""
        logger.info(f"{instance_name} 自适应基准值: {bl:.2f}A, σ={baseline_calc.std:.2f}A, "
                     f"稳态范围=[{baseline_calc.stable_min:.2f}, {baseline_calc.stable_max:.2f}]A, "
                     f"预警阈值={baseline_calc.warning_threshold:.2f}A, "
                     f"累计样本={baseline_calc.sample_count}{cold_tag}{fb_tag}")
    else:
        logger.info(f"{instance_name} 基准值不可用，预警将使用回退逻辑")

    # 1. IQR 粗筛
    iqr_anomalies, _, _ = detect_anomalies_iqr(current_values)
    # 2. 残差检测（向量化）
    residual_anomalies, _, _ = detect_anomalies_residual(current_values)
    # 3. 波动率检测（向量化）
    volatility_anomalies, _, _ = detect_anomalies_volatility(current_values)
    # 4. 0值异常检测
    zero_anomalies = detect_anomalies_zero(current_values)
    # 5. 高值异常检测
    high_value_anomalies = np.zeros(len(current_values), dtype=bool)
    high_threshold = CONFIG['high_threshold']
    high_min = CONFIG['high_min_duration']
    i = 0
    while i < len(current_values):
        if current_values[i] > high_threshold:
            j = i
            while j < len(current_values) and current_values[j] > high_threshold:
                j += 1
            if (j - i) >= high_min:
                high_value_anomalies[i:j] = True
            i = j
        else:
            i += 1
    # 合并
    if np.sum(zero_anomalies) > 0:
        combined = (iqr_anomalies & residual_anomalies & volatility_anomalies) | zero_anomalies | high_value_anomalies
    else:
        combined = (iqr_anomalies & residual_anomalies & volatility_anomalies) | high_value_anomalies
    # 6. 孤立森林复核
    data_reshaped = current_values.reshape(-1, 1)
    if_model = IsolationForest(n_estimators=CONFIG['if_n_estimators'], contamination='auto', random_state=42)
    if_model.fit(data_reshaped)
    if_scores = -if_model.score_samples(data_reshaped)
    if_threshold = np.percentile(if_scores, CONFIG['if_percentile'])
    if_anomalies = if_scores > if_threshold
    # 7. 综合最终结果
    final_anomalies = np.zeros(len(current_values), dtype=bool)
    for i in range(len(current_values)):
        if zero_anomalies[i]:
            final_anomalies[i] = True
        elif combined[i]:
            final_anomalies[i] = if_anomalies[i]
    # 8. 自编码器补充检测
    if CONFIG['ae_enabled'] and HAS_PYTORCH:
        try:
            ae_anomalies, ae_mse = autoencoder_detect(current_values)
            final_anomalies = final_anomalies | ae_anomalies
        except Exception as e:
            logger.warning(f"{instance_name} 自编码器检测失败: {e}")
    zero_positions = np.where(zero_anomalies)[0]
    final_anomalies = apply_time_context_constraint(final_anomalies)
    final_anomalies[zero_positions] = True

    # 9. 跳闸报警（基于组内平均值 + 分级告警）
    if group_avg_values is not None and len(group_avg_values) == len(current_values):
        overall_group_avg = np.mean(group_avg_values)
        if overall_group_avg < CONFIG['stop_state_current']:
            logger.info(f'{instance_name} 组平均电流 {overall_group_avg:.2f}A < {CONFIG["stop_state_current"]}A，判定为停机状态，跳过跳闸报警')
            pass
        else:
            i = 0
            while i < len(current_values):
                if (group_avg_values[i] > CONFIG['trip_group_avg_threshold'] and
                    current_values[i] < CONFIG['trip_self_threshold']):
                    j = i
                    while (j < len(current_values) and
                           group_avg_values[j] > CONFIG['trip_group_avg_threshold'] and
                           current_values[j] < CONFIG['trip_self_threshold']):
                        j += 1
                    duration = j - i
                    if duration >= CONFIG['trip_min_duration']:
                        alert_type = '严重跳闸报警' if duration >= CONFIG['zero_severe_duration'] else '跳闸报警'
                        detection_results.append({
                            'start_idx': i, 'end_idx': j - 1,
                            'start_time': time_index[i], 'end_time': time_index[j - 1],
                            'duration': (time_index[j - 1] - time_index[i]).total_seconds(),
                            'alert_type': alert_type,
                        })
                    i = j
                else:
                    i += 1
    else:
        i = 0
        while i < len(current_values):
            if zero_anomalies[i] and final_anomalies[i]:
                j = i
                while j < len(current_values) and zero_anomalies[j] and final_anomalies[j]:
                    j += 1
                duration = j - i
                if duration >= CONFIG['zero_min_duration']:
                    alert_type = '严重跳闸报警' if duration >= CONFIG['zero_severe_duration'] else '跳闸报警'
                    detection_results.append({
                        'start_idx': i, 'end_idx': j - 1,
                        'start_time': time_index[i], 'end_time': time_index[j - 1],
                        'duration': (time_index[j - 1] - time_index[i]).total_seconds(),
                        'alert_type': alert_type,
                    })
                i = j
            else:
                i += 1

    # 9.5 v5 卡阻早期预警（线性趋势检测 — 只报持续线性上升，过滤尖峰和波动）
    # 核心改进：R²线性度检验 + 单调性比率 + 最小升幅 + 长分析窗口
    analysis_win_sec = CONFIG['warning_analysis_window']  # 趋势分析窗口(秒)
    min_duration_sec = CONFIG['warning_min_duration']     # 最小告警持续时间(秒)
    slope_thresh = CONFIG['warning_trend_slope']          # 斜率阈值(A/s)
    min_r2 = CONFIG['warning_min_r2']                     # 最小R²
    min_mono = CONFIG['warning_min_monotonicity']          # 最小单调性
    min_rise = CONFIG['warning_min_rise']                  # 最小升幅(A)

    # 计算采样率（点数/秒），用于时间↔点数转换
    if len(time_index) >= 2:
        dt_avg = (time_index[-1] - time_index[0]).total_seconds() / (len(time_index) - 1)
        samples_per_sec = max(1, round(1.0 / dt_avg)) if dt_avg > 0 else 2
    else:
        samples_per_sec = 2
    analysis_win_pts = analysis_win_sec * samples_per_sec  # 分析窗口对应的点数
    min_dur_pts = min_duration_sec * samples_per_sec       # 最小持续时间对应的点数

    i = 0
    while i <= len(current_values) - analysis_win_pts:
        # 条件1：分析窗口内超过一半的点超出基准值（不是单个尖峰）
        window = current_values[i:i + analysis_win_pts]
        if bl is not None:
            above_count = int(np.sum(window > baseline_calc.warning_threshold))
        else:
            above_count = int(np.sum(window > 6.0))
        if above_count < analysis_win_pts * 0.4:
            i += 1
            continue

        # 用真实时间(秒)做线性回归，斜率单位为 A/s
        t_start = time_index[i].timestamp()
        t_sec = np.array([(time_index[i + k].timestamp() - t_start) for k in range(len(window))])
        slope, intercept = np.polyfit(t_sec, window, 1)

        # 条件2：斜率 > 阈值（持续上升）
        if slope <= slope_thresh:
            i += 1
            continue

        # 条件3：R² ≥ 阈值（强线性关系，过滤波动/尖峰）
        corr = np.corrcoef(t_sec, window)[0, 1]
        r2 = corr ** 2 if not np.isnan(corr) else 0.0
        if r2 < min_r2:
            i += 1
            continue

        # 条件4：单调性 ≥ 阈值（大部分步进为上升，过滤振荡）
        diffs = np.diff(window)
        mono_ratio = float(np.sum(diffs > 0) / len(diffs)) if len(diffs) > 0 else 0
        if mono_ratio < min_mono:
            i += 1
            continue

        # 条件5：窗口内最小到最大升幅 ≥ 阈值（有实质性升高）
        total_rise = float(np.max(window) - np.min(window))
        if total_rise < min_rise:
            i += 1
            continue

        # ✓ 所有条件满足 — 初始窗口确认为线性上升趋势
        # 向后扩展：检查趋势是否继续
        j = i + analysis_win_pts
        while j < len(current_values) - samples_per_sec:
            ext_end = min(j + samples_per_sec, len(current_values))
            ext_start = max(0, ext_end - analysis_win_pts)
            ext_window = current_values[ext_start:ext_end]
            t_ext_start = time_index[ext_start].timestamp()
            t_ext = np.array([(time_index[ext_start + k].timestamp() - t_ext_start) for k in range(len(ext_window))])
            ext_slope = np.polyfit(t_ext, ext_window, 1)[0]
            if ext_slope <= 0:
                break
            j += samples_per_sec

        end = min(j - 1, len(current_values) - 1)
        actual_duration = (time_index[end] - time_index[i]).total_seconds()

        # 最终检查：实际持续时间 ≥ 最小持续时间
        if actual_duration >= min_duration_sec:
            detection_results.append({
                'start_idx': i, 'end_idx': end,
                'start_time': time_index[i], 'end_time': time_index[end],
                'duration': actual_duration,
                'alert_type': '卡阻预警',
                'baseline': bl,
                'slope': float(slope),
                'r2': float(r2),
                'monotonicity': float(mono_ratio),
            })
            logger.info(
                f"{instance_name} 卡阻预警: {time_index[i]}~{time_index[end]}, "
                f"基准={bl:.2f}A, 斜率={slope:.4f}A/s, R²={r2:.2f}, "
                f"单调={mono_ratio:.0%}, 升幅={total_rise:.2f}A" if bl else
                f"{instance_name} 卡阻预警(回退): {time_index[i]}~{time_index[end]}, "
                f"R²={r2:.2f}, 单调={mono_ratio:.0%}"
            )
            i = end + 1
            continue
        i += 1

    # 10. 卡阻报警（加入转速辅助判断 + 基于组内平均值的相对阈值）
    skip_block = False
    if speed_avg is not None and speed_avg < 1.0:
        logger.info(f"{instance_name} 转速较低({speed_avg:.2f})，降低卡阻检测灵敏度")
        skip_block = True
    # 10.1 基于组内平均值的卡阻检测
    if group_avg_values is not None and len(group_avg_values) == len(current_values):
        i = 0
        while i < len(current_values):
            if (current_values[i] > group_avg_values[i] * CONFIG['block_relative_threshold'] and
                current_values[i] - group_avg_values[i] > CONFIG['block_diff_threshold']):
                j = i
                while (j < len(current_values) and
                       current_values[j] > group_avg_values[j] * CONFIG['block_relative_threshold'] and
                       current_values[j] - group_avg_values[j] > CONFIG['block_diff_threshold']):
                    j += 1
                if (j - i) >= CONFIG['block_min_duration']:
                    if skip_block:
                        logger.info(f"{instance_name} 检测到相对卡阻但转速低({speed_avg:.2f})，跳过")
                    else:
                        detection_results.append({
                            'start_idx': i, 'end_idx': j - 1,
                            'start_time': time_index[i], 'end_time': time_index[j - 1],
                            'duration': (time_index[j - 1] - time_index[i]).total_seconds(),
                            'alert_type': '卡阻报警',
                        })
                i = j
            else:
                i += 1
    else:
        i = 0
        while i < len(current_values):
            if high_value_anomalies[i] and final_anomalies[i]:
                j = i
                while j < len(current_values) and high_value_anomalies[j] and final_anomalies[j]:
                    j += 1
                if (j - i) >= CONFIG['block_min_duration']:
                    if skip_block:
                        logger.info(f"{instance_name} 检测到高电流但转速低({speed_avg:.2f})，跳过卡阻报警")
                    else:
                        detection_results.append({
                            'start_idx': i, 'end_idx': j - 1,
                            'start_time': time_index[i], 'end_time': time_index[j - 1],
                            'duration': (time_index[j - 1] - time_index[i]).total_seconds(),
                            'alert_type': '卡阻报警',
                        })
                i = j
            else:
                i += 1

    # 11. v5 趋势报警（基准值偏差 + 电流持续上升检测）
    # 替换v3的固定3.5A最小电流：使用基准值偏差作为触发前提
    try:
        trend_min_duration = CONFIG.get('trend_min_duration', 60)
        trend_threshold_slope = CONFIG.get('trend_threshold_slope', 0.002)
        trend_threshold_diff = CONFIG.get('trend_threshold_diff', 0.5)
        trend_max_current = CONFIG.get('trend_max_current', 15.0)
        window_size = trend_min_duration

        if len(current_values) >= window_size:
            i = 0
            while i <= len(current_values) - window_size:
                window_values = current_values[i:i+window_size]
                window_times = np.arange(window_size)
                slope, _, r_value, _, _ = scipy_stats.linregress(window_times, window_values)
                diff = window_values[-1] - window_values[0]

                # v5: 基准值偏差条件替代固定3.5A阈值
                window_mean = np.mean(window_values)
                if bl is not None:
                    # 个体化条件：窗口均值 > baseline + k * σ
                    baseline_exceeded = window_mean > baseline_calc.warning_threshold
                else:
                    # 回退：使用v3固定阈值
                    baseline_exceeded = window_values[0] > CONFIG['trend_min_current']

                if (baseline_exceeded and
                    slope > trend_threshold_slope and
                    abs(diff) > trend_threshold_diff and
                    window_values[-1] < trend_max_current and
                    np.min(window_values) > 2.0 and
                    r_value ** 2 > 0.2):
                    # 停机过滤：窗口前60秒内有无停机
                    if i > 60 and np.any(current_values[max(0, i-60):i] < 2.0):
                        i += 1
                        continue
                    # 扩展趋势区间
                    start_idx = i
                    while start_idx > 0 and current_values[start_idx] > current_values[start_idx - 1] - 0.3:
                        start_idx -= 1
                    end_idx = i + window_size - 1
                    while end_idx < len(current_values) - 1 and current_values[end_idx] < current_values[end_idx + 1] + 0.3:
                        end_idx += 1
                    extended_diff = current_values[end_idx] - current_values[start_idx]
                    extended_duration = (time_index[end_idx] - time_index[start_idx]).total_seconds()
                    detection_results.append({
                        'start_idx': start_idx, 'end_idx': end_idx,
                        'start_time': time_index[start_idx], 'end_time': time_index[end_idx],
                        'duration': extended_duration,
                        'alert_type': '电流持续升高',
                        'slope': float(slope), 'diff': float(extended_diff),
                        'baseline': bl,
                    })
                    logger.info(f"{instance_name} 检测到电流持续升高: {time_index[start_idx]} ~ {time_index[end_idx]}, "
                                f"持续{extended_duration:.0f}秒, 斜率{slope:.4f}A/s, 变化量{extended_diff:.2f}A"
                                + (f", 基准{bl:.2f}A" if bl else ""))
                    i = end_idx + 1
                else:
                    i += 1
    except Exception as e:
        logger.warning(f"{instance_name} 趋势检测失败: {e}")

    return detection_results

# ==================== 共性问题分析 ====================

def analyze_common_issues(detection_results, total_rollers):
    """分析共性问题，返回 list（支持多种类型）

    注意：affected_ratio 基于唯一辊道数计算，而非告警条目总数。
    单个辊道在同一窗口内可能产生多条同类型告警，必须去重后计算比例。

    触发条件（OR 逻辑，满足任一即可）：
      - affected_ratio >= common_ratio（比例条件，适用于大部分辊道活跃的场景）
      - unique_count >= common_min_rollers（绝对数量条件，避免停机辊道拉低比例导致漏检）
    """
    common_issues_list = []
    alerts_by_type = {}
    for instance_name, alerts in detection_results.items():
        for alert in alerts:
            alert_type = alert['alert_type']
            if alert_type not in alerts_by_type:
                alerts_by_type[alert_type] = []
            alerts_by_type[alert_type].append({
                'instance': instance_name,
                'start_time': alert['start_time'],
                'end_time': alert['end_time'],
                'duration': alert['duration']
            })
    min_rollers = CONFIG.get('common_min_rollers', 5)
    for alert_type, alerts in alerts_by_type.items():
        # 使用唯一辊道数而非告警条目总数计算影响比例
        unique_rollers = set(a['instance'] for a in alerts)
        unique_count = len(unique_rollers)
        affected_ratio = unique_count / total_rollers if total_rollers > 0 else 0
        # OR 条件：比例达标 或 绝对数量达标
        ratio_met = affected_ratio >= CONFIG['common_ratio']
        count_met = unique_count >= min_rollers
        logger.info(f"共性问题候选: {alert_type}，唯一辊道 {unique_count}/{total_rollers}，"
                     f"比例 {affected_ratio:.2f}（告警条目 {len(alerts)} 条），"
                     f"ratio_met={ratio_met}, count_met={count_met}(>={min_rollers})")
        if ratio_met or count_met:
            start_times = [a['start_time'] for a in alerts]
            end_times = [a['end_time'] for a in alerts]
            min_start, max_start = min(start_times), max(start_times)
            max_end = max(end_times)
            time_diff = (max_start - min_start).total_seconds()
            if time_diff <= CONFIG['common_time_diff']:
                issue = {
                    'issue_type': alert_type,
                    'affected_rollers': unique_count,
                    'affected_ratio': affected_ratio,
                    'start_time': min_start, 'end_time': max_end,
                    'duration': (max_end - min_start).total_seconds(),
                }
                common_issues_list.append(issue)
                trigger_reason = '比例达标' if ratio_met else f'绝对数量>={min_rollers}'
                logger.info(f"检测到共性问题: {alert_type}，影响 {unique_count}/{total_rollers}，"
                             f"比例: {affected_ratio:.2f}，时间跨度: {time_diff:.0f}s，触发原因: {trigger_reason}")
            else:
                logger.info(f"共性问题未成立（时间跨度超限）: {alert_type}，"
                             f"time_diff={time_diff:.0f}s > {CONFIG['common_time_diff']}s")
        else:
            logger.info(f"共性问题未成立（比例不足且数量不足）: {alert_type}，"
                         f"ratio={affected_ratio:.2f}<{CONFIG['common_ratio']}, "
                         f"count={unique_count}<{min_rollers}")
    return common_issues_list

# ==================== 数据库操作（带断线重连+超时控制） ====================

class DBConnector:
    """数据库连接器，支持断线重连和超时控制"""
    def __init__(self, db_config):
        self.config = db_config
        self.connection = None

    def connect(self):
        try:
            self.connection = pymysql.connect(
                host=self.config['host'], port=self.config['port'],
                user=self.config['user'], password=self.config['password'],
                database=self.config['database'], charset=self.config.get('charset', 'utf8mb4'),
                connect_timeout=30, read_timeout=120, write_timeout=120
            )
            logger.info("数据库连接成功")
        except Exception as e:
            logger.error(f"数据库连接失败: {e}")
            self.connection = None

    def ensure_connected(self):
        if self.connection is None:
            self.connect()
            return
        try:
            self.connection.ping(reconnect=True)
        except Exception:
            logger.warning("数据库连接断开，正在重连...")
            self.connect()

    def insert_alert(self, instance_name, alert_type, alert_time, start_time, end_time, duration, description):
        self.ensure_connected()
        if not self.connection:
            return None
        try:
            cursor = self.connection.cursor()
            cursor.execute(
                "INSERT INTO roller_alerts (instance_name, alert_type, alert_time, start_time, end_time, duration, description) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (instance_name, alert_type, alert_time, start_time, end_time, duration, description))
            self.connection.commit()
            return cursor.lastrowid
        except Exception as e:
            logger.error(f"插入告警失败: {e}")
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
                "SELECT id FROM roller_alerts WHERE instance_name = %s AND alert_type = %s "
                "AND alert_time > DATE_SUB(NOW(), INTERVAL %s MINUTE) LIMIT 1",
                (instance_name, alert_type, minutes))
            return cursor.fetchone() is not None
        except Exception as e:
            logger.warning(f"检查近期告警失败: {e}")
            return True

    def close(self):
        if self.connection:
            try:
                self.connection.close()
                logger.info("数据库连接已关闭")
            except Exception:
                pass
            self.connection = None

# ==================== 主检测函数 ====================

def run_detection(db_connector=None, end_dt=None):
    """执行一次异常检测（v5 自适应基准值策略）

    Args:
        db_connector: 数据库连接器，None则不写库
        end_dt: 自定义检测结束时间，None则使用当前时间
    """
    try:
        logger.info("=" * 60)
        logger.info("开始执行异常检测 v5（自适应基准值 + 趋势预警）")
        logger.info("=" * 60)

        if end_dt is None:
            end_dt = datetime.datetime.now()
        start_dt = end_dt - datetime.timedelta(minutes=CONFIG['window_minutes'])
        start_ts = int(start_dt.timestamp() * 1000)
        end_ts = int(end_dt.timestamp() * 1000)
        logger.info(f'监测时间范围: {start_dt} 到 {end_dt}')

        if getattr(sys, 'frozen', False):
            current_dir = os.path.dirname(sys.executable)
        else:
            current_dir = os.path.dirname(os.path.abspath(__file__))
        csv_path = os.path.join(current_dir, 'meter_ledger.csv')
        if not os.path.exists(csv_path):
            csv_path = os.path.join(current_dir, 'CLGD', 'meter_ledger.csv')

        current_data = load_current_data_from_api(csv_path, start_ts, end_ts)
        if not current_data:
            logger.warning('未获取到任何数据')
            return
        logger.info(f'成功获取 {len(current_data)} 个辊道的数据')

        # 读取CSV建立 instance_name -> group_name 映射
        instance_group_map = {}
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                instance_name = row.get('instance_name')
                gdmc = row.get('GDMC', '')
                if instance_name and gdmc and not gdmc.endswith('ZS'):
                    instance_group_map[instance_name] = gdmc

        # 获取转速数据（组级）
        speed_data = load_speed_data_from_api(csv_path, start_ts, end_ts)
        if speed_data:
            logger.info(f'成功获取 {len(speed_data)} 个组的转速数据')
            for group_name, df in speed_data.items():
                avg_speed = df['speed'].mean()
                logger.info(f'组 {group_name} 平均转速: {avg_speed:.2f}')
                if avg_speed < 0.5:
                    logger.info(f'组 {group_name} 转速≈0，判定为停机状态')
        else:
            logger.warning('未获取到转速数据，将仅使用电流数据检测')

        # 运行状态聚类
        extractor = StateExtractor(current_data, interval=60)
        state_info = extractor.classify_states()
        if state_info['stop_ratio'] >= CONFIG['stop_state_ratio']:
            logger.info(f'检测到停棍状态（停机比例 {state_info["stop_ratio"]:.2f} >= {CONFIG["stop_state_ratio"]}），跳过检测')
            return

        # ===== v5: 加载持久化基准值存储 =====
        baseline_store = GlobalBaselineStore()

        # 并行检测（带转速信息 + 组内平均值 + 个体基准值）
        group_avg_current = {}
        for name, df in current_data.items():
            group_name = instance_group_map.get(name, '')
            if group_name:
                if group_name not in group_avg_current:
                    group_avg_current[group_name] = []
                group_avg_current[group_name].append(df['current'])
        for group_name, series_list in group_avg_current.items():
            if len(series_list) > 0:
                combined = pd.concat(series_list, axis=1)
                group_avg_current[group_name] = combined.mean(axis=1)
            else:
                group_avg_current[group_name] = None

        def process_roller(name, df):
            group_name = instance_group_map.get(name, '')
            speed_avg = None
            speed_values = None
            if group_name and group_name in speed_data:
                speed_avg = speed_data[group_name]['speed'].mean()
                # 构建与df对齐的转速序列，供基准值计算使用
                speed_series = speed_data[group_name]['speed']
                common_idx = df.index.intersection(speed_series.index)
                if len(common_idx) > 0:
                    speed_values = speed_series.reindex(df.index, method='nearest').values
                if speed_avg < 0.5:
                    logger.info(f'{name} 所属组 {group_name} 转速≈0({speed_avg:.2f})，跳过检测（正常停机）')
                    return name, []
            group_avg_values = None
            if group_name and group_name in group_avg_current and group_avg_current[group_name] is not None:
                group_avg_series = group_avg_current[group_name]
                common_index = df.index.intersection(group_avg_series.index)
                if len(common_index) > 0:
                    group_avg_values = group_avg_series.reindex(df.index, method='nearest').values
            alerts = full_detection(df, name, speed_avg, group_avg_values, speed_values, baseline_store=baseline_store)
            if alerts:
                logger.info(f'{name} 检测到 {len(alerts)} 个告警')
            return name, alerts

        all_results = {}
        max_workers = min(8, len(current_data))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(process_roller, n, df): n for n, df in current_data.items()}
            for future in as_completed(futures):
                name = futures[future]
                try:
                    n, alerts = future.result()
                    all_results[n] = alerts
                except Exception as e:
                    logger.error(f'处理 {name} 时出错: {e}')
                    all_results[name] = []

        # ===== v5: 保存更新后的基准值到文件 =====
        baseline_store.save()

        # 共性问题分析：使用活跃辊道数（排除停机跳过的）作为分母，避免分母虚高
        active_roller_count = sum(1 for name in all_results
                                  if not (speed_data and
                                          instance_group_map.get(name, '') in speed_data and
                                          speed_data[instance_group_map.get(name, '')]['speed'].mean() < 0.5))
        logger.info(f'活跃辊道数: {active_roller_count}/{len(current_data)}（排除停机辊道后用于共性问题比例计算）')
        common_issues_list = analyze_common_issues(all_results, max(active_roller_count, 1))

        # 汇总
        total_alerts = total_trip = total_severe_trip = total_block = total_trend = 0
        for alerts in all_results.values():
            total_alerts += len(alerts)
            for a in alerts:
                if a['alert_type'] == '跳闸报警':
                    total_trip += 1
                elif a['alert_type'] == '严重跳闸报警':
                    total_severe_trip += 1
                elif a['alert_type'] == '卡阻报警':
                    total_block += 1
                elif a['alert_type'] in ('卡阻预警', '电流持续升高'):
                    total_trend += 1

        logger.info(f'总告警: {total_alerts} | 跳闸: {total_trip} | 严重跳闸: {total_severe_trip} | 卡阻: {total_block} | 趋势预警: {total_trend}')
        if common_issues_list:
            for ci in common_issues_list:
                logger.info(f'共性问题: {ci["issue_type"]}，影响 {ci["affected_rollers"]} 个辊道，持续 {ci["duration"]:.1f}s')

        # 数据库写入
        if db_connector:
            logger.info('正在将非共性问题告警写入数据库...')
            if common_issues_list:
                for ci in common_issues_list:
                    logger.info(f'共性问题过滤条件: type={ci["issue_type"]}, '
                                 f'time=[{ci["start_time"]} ~ {ci["end_time"]}], '
                                 f'rollers={ci["affected_rollers"]}, ratio={ci["affected_ratio"]:.2f}')
            inserted = skipped = common_skipped = 0
            for instance_name, alerts in all_results.items():
                for alert in alerts:
                    is_common = False
                    for ci in common_issues_list:
                        if (alert['alert_type'] == ci['issue_type'] and
                            alert['start_time'] <= ci['end_time'] and
                            alert['end_time'] >= ci['start_time']):
                            is_common = True
                            break
                    if is_common:
                        common_skipped += 1
                        logger.debug(f"共性问题跳过: {instance_name} [{alert['alert_type']}]")
                        continue
                    if db_connector.check_recent_alert(instance_name, alert['alert_type']):
                        skipped += 1
                        continue
                    alert_time = datetime.datetime.now()
                    bl_info = f", 基准{alert['baseline']:.2f}A" if alert.get('baseline') else ""
                    if '跳闸' in alert['alert_type']:
                        desc = f"{instance_name} 检测到{alert['alert_type']}，电流小于{CONFIG['zero_threshold']}A，持续 {alert['duration']:.1f} 秒"
                    elif '趋势' in alert['alert_type'] or '升高' in alert['alert_type']:
                        slope = alert.get('slope', 0)
                        diff = alert.get('diff', 0)
                        desc = f"{instance_name} 检测到{alert['alert_type']}，斜率{slope:.4f}A/s，变化量{diff:.2f}A，持续 {alert['duration']:.1f} 秒{bl_info}"
                    elif '预警' in alert['alert_type']:
                        slope = alert.get('slope', 0)
                        desc = f"{instance_name} 检测到{alert['alert_type']}，斜率{slope:.4f}A/s，持续 {alert['duration']:.1f} 秒{bl_info}"
                    else:
                        desc = f"{instance_name} 检测到{alert['alert_type']}，电流大于{CONFIG['high_threshold']}A，持续 {alert['duration']:.1f} 秒"
                    aid = db_connector.insert_alert(instance_name, alert['alert_type'], alert_time,
                                                     alert['start_time'], alert['end_time'], alert['duration'], desc)
                    if aid:
                        inserted += 1
                        logger.info(f"已写入: {instance_name} [{alert['alert_type']}], 持续 {alert['duration']:.1f}s")
            logger.info(f'数据库写入: 新增 {inserted} 条, 去重跳过 {skipped} 条, 共性问题跳过 {common_skipped} 条')

    except Exception as e:
        logger.error(f"程序运行出错: {e}")
        import traceback
        logger.error(traceback.format_exc())

# ==================== 主函数 ====================

def main():
    logger.info("=" * 60)
    logger.info("启动异常检测 v5（自适应基准值 + 趋势预警 + 状态聚类 + 自编码器 + 数据库持久化）")
    logger.info(f"执行周期: 每{CONFIG['interval_seconds']}秒 | 窗口: {CONFIG['window_minutes']}分钟")
    logger.info(f"自编码器: {'启用' if CONFIG['ae_enabled'] and HAS_PYTORCH else '未启用/PyTorch不可用'}")
    logger.info(f"基准值预警: 超出 baseline + {CONFIG['warning_sigma_multiplier']}σ 时触发（个体化标准差倍数）")
    logger.info(f"基准值持久化: {CONFIG['baseline_persist_file']} (EMA α_base={CONFIG['baseline_ema_alpha_base']}, max_samples={CONFIG['baseline_ema_max_samples']})")
    logger.info("=" * 60)

    db_config = {
        'host': '10.51.190.70', 'port': 3306,
        'user': 'test', 'password': '1234',
        'database': 'laminar_rt_db', 'charset': 'utf8mb4'
    }
    db = DBConnector(db_config)
    db.connect()

    while True:
        try:
            run_detection(db)
        except Exception as e:
            logger.error(f"检测执行出错: {e}")
        logger.info(f"等待 {CONFIG['interval_seconds']} 秒后执行下一次检测...")
        time.sleep(CONFIG['interval_seconds'])

if __name__ == '__main__':
    main()
