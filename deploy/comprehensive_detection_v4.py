"""
综合异常检测 v4（运行阶段分治策略 + 动态归一化 + 非稳态清洗）
基于 v3 架构，新增运行阶段自动识别与分阶段检测策略

核心改进：
1. 阶段识别模块：自动将辊道运行划分为空载/带载/启动/稳定运行四个阶段
   - 量化识别标准：空载(电流<1.5A & 转速<10)、启动(电流突增率>0.5A/s)、
     带载(电流1.5-6A & 转速>30)、稳定(电流波动<0.5A & 转速正常)
2. 分阶段建模：各阶段拥有独立的电流基线、波动特征和检测阈值
3. 策略路由：根据识别阶段自动选择对应的检测模型分支
4. 动态归一化：各阶段独立计算滑动基线（中位数/均值），检测时消除幅值差异
5. 非稳态清洗：自动剔除启动冲击（3s内变化率>3A/s）和传感器跳变（单点与前后1s均值差异>2A）
6. 接口兼容：保持与 v3 相同的数据输入输出格式

检测流程：
  原始数据 → 非稳态清洗 → 阶段识别 → 动态归一化 → 分阶段检测 → 告警输出

运行阶段定义：
- IDLE(空载):   电流极低(<1.5A)，转速接近0，产线无钢
- STARTUP(启动): 电流快速变化，从低到高的过渡阶段
- LOADED(带载): 电流在正常范围(1.5-6A)，转速正常(>30)，产线有钢
- STABLE(稳定): 电流波动小，基线稳定，产线满负荷稳定运行
"""

import numpy as np
import pandas as pd
import matplotlib
matplotlib.use('Agg')
from sklearn.ensemble import IsolationForest
from sklearn.cluster import KMeans
import datetime
import os
import sys
import pymysql
import logging
import csv
import requests
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from enum import Enum, auto
from dataclasses import dataclass
from typing import Dict, List, Tuple, Optional, Any

# PyTorch 自编码器（可选依赖）
try:
    import torch
    import torch.nn as nn
    import torch.optim as optim
    HAS_PYTORCH = True
except ImportError:
    HAS_PYTORCH = False

# ==================== 运行阶段枚举定义 ====================

class RunningPhase(Enum):
    """辊道运行阶段枚举"""
    IDLE = "空载"       # 电流极低，转速≈0
    STARTUP = "启动"    # 电流快速变化，过渡阶段
    LOADED = "带载"     # 电流正常，转速正常，产线有钢
    STABLE = "稳定"     # 电流稳定，波动小
    UNKNOWN = "未知"    # 无法识别


# ==================== 阶段配置数据结构 ====================

@dataclass
class PhaseConfig:
    """单个运行阶段的检测配置"""
    # IQR检测
    iqr_factor: float = 3.0
    # 残差检测
    residual_window: int = 20
    residual_percentile: int = 95
    # 波动率检测
    volatility_window: int = 5
    volatility_percentile: int = 95
    # 0值异常
    zero_threshold: float = 1.0
    zero_min_duration: int = 3
    zero_severe_duration: int = 600
    # 高值异常
    high_threshold: float = 9.0
    high_min_duration: int = 3
    # 卡阻报警
    block_min_duration: int = 5
    # 孤立森林
    if_n_estimators: int = 100
    if_percentile: int = 80
    # 时间上下文约束
    context_k: int = 4
    # 自编码器
    ae_enabled: bool = True
    ae_epochs: int = 20
    ae_percentile: int = 95
    # 阶段描述
    description: str = ""


# ==================== v4 全局配置 ====================

CONFIG = {
    # IQR 异常检测（全局默认，各阶段可覆盖）
    'iqr_factor': 3.0,
    'residual_window': 20,
    'residual_percentile': 95,
    'volatility_window': 5,
    'volatility_percentile': 95,
    'zero_threshold': 1.0,
    'zero_min_duration': 3,
    'zero_max_duration': None,
    'zero_severe_duration': 600,
    'high_threshold': 9.0,
    'high_min_duration': 3,
    'block_min_duration': 5,
    'if_n_estimators': 100,
    'if_percentile': 80,
    'context_k': 4,
    # 共性问题
    'common_ratio': 0.6,
    'common_time_diff': 300,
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
    # 阶段识别参数
    'phase_idle_current_max': 1.5,
    'phase_idle_speed_max': 10.0,
    'phase_loaded_current_min': 1.5,
    'phase_loaded_current_max': 6.0,
    'phase_loaded_speed_min': 30.0,
    'phase_startup_current_rise_rate': 0.5,  # A/秒
    'phase_startup_duration_max': 30,        # 启动阶段最长持续时间（秒）
    'phase_stable_std_max': 0.5,            # 稳定阶段最大电流标准差
    'phase_stable_mean_min': 2.0,
    'phase_stable_mean_max': 6.0,
    # 动态归一化参数
    'norm_baseline_window': 60,              # 基线滑动窗口大小（秒）
    'norm_baseline_method': 'median',        # 基线计算方法：median/mean
    'norm_min_samples': 10,                # 归一化最小样本数
    # 非稳态数据清洗参数
    'clean_startup_rise_rate': 3.0,          # 启动冲击：3秒内电流变化率 > 3 A/s
    'clean_startup_window': 3,               # 启动冲击检测窗口（秒）
    'clean_sensor_jump_diff': 2.0,           # 传感器跳变：单点与前后1s均值差异 > 2 A
    'clean_sensor_window': 1,                # 传感器跳变前后窗口（秒）
    'clean_min_valid_ratio': 0.5,            # 清洗后有效数据比例阈值
}

# ==================== 各阶段独立检测配置 ====================

PHASE_CONFIGS: Dict[RunningPhase, PhaseConfig] = {
    RunningPhase.IDLE: PhaseConfig(
        iqr_factor=4.0,                # 空载时放宽IQR检测
        residual_window=20,
        residual_percentile=98,         # 提高残差阈值，减少误报
        volatility_window=5,
        volatility_percentile=98,
        zero_threshold=0.5,            # 空载时0值阈值更低（更容易触发跳闸检测）
        zero_min_duration=3,
        zero_severe_duration=600,
        high_threshold=8.0,            # 空载时高值阈值提高（避免轻微波动误报）
        high_min_duration=5,            # 空载时高值持续时间要求更长
        block_min_duration=5,
        if_n_estimators=100,
        if_percentile=85,
        context_k=4,
        ae_enabled=False,               # 空载时禁用自编码器（数据太少）
        ae_epochs=20,
        ae_percentile=95,
        description="空载阶段：产线无钢，电流极低，主要检测跳闸和意外通电"
    ),
    RunningPhase.STARTUP: PhaseConfig(
        iqr_factor=3.5,
        residual_window=10,             # 启动时缩短窗口，更快响应
        residual_percentile=90,         # 降低残差阈值，更敏感
        volatility_window=3,            # 启动时缩短波动率窗口
        volatility_percentile=85,       # 降低波动率阈值，更敏感
        zero_threshold=1.0,
        zero_min_duration=3,
        zero_severe_duration=600,
        high_threshold=10.0,            # 启动时允许更高的电流
        high_min_duration=5,            # 启动时高值持续时间要求更长
        block_min_duration=10,          # 启动时卡阻检测要求更长时间
        if_n_estimators=100,
        if_percentile=85,
        context_k=4,
        ae_enabled=False,               # 启动时禁用自编码器（数据不稳定）
        ae_epochs=20,
        ae_percentile=95,
        description="启动阶段：电流快速变化，过渡状态，检测启动异常和卡阻"
    ),
    RunningPhase.LOADED: PhaseConfig(
        iqr_factor=3.0,                 # 带载时使用标准参数
        residual_window=20,
        residual_percentile=95,
        volatility_window=5,
        volatility_percentile=95,
        zero_threshold=1.0,
        zero_min_duration=3,
        zero_severe_duration=600,
        high_threshold=9.0,
        high_min_duration=3,
        block_min_duration=5,
        if_n_estimators=100,
        if_percentile=80,
        context_k=4,
        ae_enabled=True,
        ae_epochs=20,
        ae_percentile=95,
        description="带载阶段：产线有钢，电流正常，标准检测策略"
    ),
    RunningPhase.STABLE: PhaseConfig(
        iqr_factor=2.5,               # 稳定时收紧IQR检测
        residual_window=20,
        residual_percentile=92,         # 降低残差阈值，更严格
        volatility_window=5,
        volatility_percentile=90,       # 降低波动率阈值，更严格
        zero_threshold=1.0,
        zero_min_duration=3,
        zero_severe_duration=600,
        high_threshold=7.5,             # 稳定时降低高值阈值，更严格
        high_min_duration=3,
        block_min_duration=5,
        if_n_estimators=100,
        if_percentile=75,               # 降低孤立森林阈值，更严格
        context_k=4,
        ae_enabled=True,
        ae_epochs=20,
        ae_percentile=92,               # 降低自编码器阈值，更严格
        description="稳定阶段：产线满负荷，电流稳定，严格检测策略"
    ),
}


# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('comprehensive_detection_v4.log', encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)


# ==================== 非稳态数据清洗模块 ====================

class DataCleaner:
    """非稳态数据段清洗与异常值剔除
    
    针对启动冲击、传感器跳变、非稳态过渡段等进行清洗，
    剔除后采用邻近有效值的线性插值或滑动窗口均值进行平滑填充。
    """
    
    def __init__(self, sampling_interval: float = 1.0):
        """
        Args:
            sampling_interval: 采样间隔（秒），默认1秒
        """
        self.sampling_interval = sampling_interval
        
    def clean(self, current_values: np.ndarray, 
              speed_values: Optional[np.ndarray] = None) -> Dict[str, Any]:
        """执行数据清洗
        
        Returns:
            包含清洗结果的字典
        """
        n = len(current_values)
        if n == 0:
            return {
                'cleaned_values': current_values.copy(),
                'mask': np.ones(n, dtype=bool),
                'startup_mask': np.zeros(n, dtype=bool),
                'jump_mask': np.zeros(n, dtype=bool),
                'removed_count': 0,
            }
        
        # 初始化掩码：True=有效，False=被剔除
        valid_mask = np.ones(n, dtype=bool)
        
        # 1. 启动冲击检测与剔除
        startup_mask = self._detect_startup_shock(current_values)
        
        # 2. 传感器跳变检测与剔除
        jump_mask = self._detect_sensor_jumps(current_values)
        
        # 3. 综合剔除
        valid_mask = valid_mask & (~startup_mask) & (~jump_mask)
        removed_count = n - np.sum(valid_mask)
        
        # 4. 剔除后插值填充
        cleaned_values = self._interpolate(current_values, valid_mask)
        
        return {
            'cleaned_values': cleaned_values,
            'mask': valid_mask,
            'startup_mask': startup_mask,
            'jump_mask': jump_mask,
            'removed_count': removed_count,
        }
    
    def _detect_startup_shock(self, current_values: np.ndarray) -> np.ndarray:
        """检测启动冲击（电流瞬态尖峰）
        
        启动冲击定义：3秒内电流变化率 > R A/s
        """
        n = len(current_values)
        startup_mask = np.zeros(n, dtype=bool)
        
        rise_rate_threshold = CONFIG['clean_startup_rise_rate']
        window_size = int(CONFIG['clean_startup_window'] / self.sampling_interval)
        
        if n < window_size + 1:
            return startup_mask
        
        # 计算滑动窗口内的电流变化率
        for i in range(window_size, n):
            # 计算window_size秒内电流变化
            current_window = current_values[i - window_size:i + 1]
            change_rate = (current_window[-1] - current_window[0]) / CONFIG['clean_startup_window']
            
            # 如果变化率超过阈值，标记为启动冲击
            if abs(change_rate) > rise_rate_threshold:
                # 标记整个窗口
                startup_mask[i - window_size:i + 1] = True
        
        return startup_mask
    
    def _detect_sensor_jumps(self, current_values: np.ndarray) -> np.ndarray:
        """检测传感器跳变
        
        跳变定义：单点与前后1s均值差异 > D A
        """
        n = len(current_values)
        jump_mask = np.zeros(n, dtype=bool)
        
        diff_threshold = CONFIG['clean_sensor_jump_diff']
        window_size = int(CONFIG['clean_sensor_window'] / self.sampling_interval)
        
        if n < 2 * window_size + 1:
            return jump_mask
        
        for i in range(window_size, n - window_size):
            # 前后窗口均值
            before_mean = np.mean(current_values[i - window_size:i])
            after_mean = np.mean(current_values[i + 1:i + window_size + 1])
            
            # 单点与前后均值的差异
            diff_before = abs(current_values[i] - before_mean)
            diff_after = abs(current_values[i] - after_mean)
            
            # 如果与前后差异都很大，标记为跳变
            if diff_before > diff_threshold and diff_after > diff_threshold:
                jump_mask[i] = True
        
        return jump_mask
    
    def _interpolate(self, values: np.ndarray, valid_mask: np.ndarray) -> np.ndarray:
        """对剔除点进行线性插值"""
        n = len(values)
        result = values.copy().astype(float)
        
        # 找到需要插值的位置
        invalid_indices = np.where(~valid_mask)[0]
        
        if len(invalid_indices) == 0:
            return result
        
        # 找到有效的边界点
        for i in invalid_indices:
            # 向前找最近的 valid 点
            left_valid = None
            for j in range(i - 1, -1, -1):
                if valid_mask[j]:
                    left_valid = j
                    break
            
            # 向后找最近的 valid 点
            right_valid = None
            for j in range(i + 1, n):
                if valid_mask[j]:
                    right_valid = j
                    break
            
            if left_valid is not None and right_valid is not None:
                # 线性插值
                left_val = result[left_valid]
                right_val = result[right_valid]
                ratio = (i - left_valid) / (right_valid - left_valid)
                result[i] = left_val + ratio * (right_val - left_val)
            elif left_valid is not None:
                result[i] = result[left_valid]
            elif right_valid is not None:
                result[i] = result[right_valid]
            else:
                # 所有点都无效，用全局均值
                result[i] = np.mean(values[valid_mask]) if np.any(valid_mask) else 0.0
        
        return result


# ==================== 动态归一化模块 ====================

class DynamicNormalizer:
    """基于工况的动态归一化
    
    按识别出的当前工况对电流进行动态归一化，
    各阶段独立计算电流基线（滑动中位数或稳态均值），
    检测时使用"(实际值 - 基线) / 阶段标准差"作为输入。
    """
    
    def __init__(self, window_size: int = 60, method: str = 'median'):
        """
        Args:
            window_size: 滑动窗口大小（采样点数）
            method: 基线计算方法 'median' 或 'mean'
        """
        self.window_size = window_size
        self.method = method
        
    def normalize(self, current_values: np.ndarray, 
                  phases: np.ndarray) -> Dict[str, Any]:
        """执行动态归一化
        
        Args:
            current_values: 原始电流序列
            phases: 每个点对应的运行阶段
            
        Returns:
            包含归一化结果的字典
        """
        n = len(current_values)
        if n == 0:
            return {
                'normalized_values': current_values.copy(),
                'baselines': np.zeros(n),
                'stds': np.ones(n),
                'z_scores': current_values.copy(),
            }
        
        baselines = np.zeros(n)
        stds = np.zeros(n)
        normalized_values = np.zeros(n)
        
        # 对每个阶段分别计算基线和标准差
        # 使用set获取唯一阶段，避免np.unique对Enum排序
        unique_phases = list(set(phases))
        
        for phase in unique_phases:
            phase_mask = (phases == phase)
            phase_indices = np.where(phase_mask)[0]
            
            if len(phase_indices) < CONFIG['norm_min_samples']:
                # 样本太少，使用全局统计
                if self.method == 'median':
                    baseline = np.median(current_values)
                else:
                    baseline = np.mean(current_values)
                std = np.std(current_values) if len(current_values) > 1 else 1.0
                
                for i in phase_indices:
                    baselines[i] = baseline
                    stds[i] = std if std > 0 else 1.0
                continue
            
            # 按时间顺序计算滑动基线
            phase_values = current_values[phase_mask]
            phase_n = len(phase_values)
            
            # 计算滑动基线和标准差
            for idx, orig_idx in enumerate(phase_indices):
                # 窗口范围
                half_window = self.window_size // 2
                start = max(0, idx - half_window)
                end = min(phase_n, idx + half_window + 1)
                
                window = phase_values[start:end]
                
                if len(window) < CONFIG['norm_min_samples']:
                    # 窗口内样本不足，扩大窗口
                    start = max(0, idx - self.window_size)
                    end = min(phase_n, idx + self.window_size + 1)
                    window = phase_values[start:end]
                
                if len(window) > 0:
                    if self.method == 'median':
                        baseline = np.median(window)
                    else:
                        baseline = np.mean(window)
                    std = np.std(window) if len(window) > 1 else 1.0
                else:
                    baseline = phase_values[idx] if phase_n > 0 else 0.0
                    std = 1.0
                
                baselines[orig_idx] = baseline
                stds[orig_idx] = std if std > 0 else 1.0
        
        # 计算归一化值和Z分数
        for i in range(n):
            normalized_values[i] = (current_values[i] - baselines[i]) / stds[i]
        
        z_scores = normalized_values.copy()
        
        return {
            'normalized_values': normalized_values,
            'baselines': baselines,
            'stds': stds,
            'z_scores': z_scores,
        }
    
    def denormalize(self, normalized_values: np.ndarray, 
                    baselines: np.ndarray, 
                    stds: np.ndarray) -> np.ndarray:
        """将归一化值还原为原始电流值"""
        return normalized_values * stds + baselines


# ==================== 阶段识别模块 ====================

class PhaseIdentifier:
    """运行阶段自动识别器
    
    基于电流特征和转速信息，将辊道运行状态划分为四个阶段。
    使用滑动窗口分析，识别每个时间窗口内的运行阶段。
    """
    
    def __init__(self, current_values: np.ndarray, speed_values: Optional[np.ndarray] = None):
        """
        Args:
            current_values: 电流序列 (A)
            speed_values: 转速序列 (rpm)，可选
        """
        self.current_values = current_values
        self.speed_values = speed_values if speed_values is not None else np.zeros(len(current_values))
        self.phases = np.full(len(current_values), RunningPhase.UNKNOWN, dtype=object)
        
    def _calculate_features(self, window: np.ndarray, speed_window: np.ndarray) -> Dict[str, float]:
        """计算窗口内的特征"""
        features = {
            'mean_current': np.mean(window),
            'std_current': np.std(window),
            'max_current': np.max(window),
            'min_current': np.min(window),
            'mean_speed': np.mean(speed_window) if len(speed_window) > 0 else 0,
            'trend': 0.0,
        }
        
        # 计算变化趋势（线性回归斜率）
        if len(window) > 1:
            x = np.arange(len(window))
            slope = np.polyfit(x, window, 1)[0]
            features['trend'] = slope
            
        return features
    
    def identify_phases(self, window_size: int = 60) -> Dict[str, Any]:
        """识别整个时间序列的运行阶段
        
        Returns:
            包含阶段信息的字典
        """
        n = len(self.current_values)
        if n == 0:
            return {'phases': self.phases, 'phase_counts': {}, 'phase_ratios': {}}
            
        # 滑动窗口分析
        half_window = window_size // 2
        
        for i in range(n):
            start_idx = max(0, i - half_window)
            end_idx = min(n, i + half_window)
            window = self.current_values[start_idx:end_idx]
            speed_window = self.speed_values[start_idx:end_idx]
            
            features = self._calculate_features(window, speed_window)
            self.phases[i] = self._classify_single_window(features)
            
        # 后处理：平滑阶段过渡，消除毛刺
        self.phases = self._smooth_phases(self.phases, min_duration=5)
        
        # 统计各阶段占比
        phase_counts = {}
        phase_ratios = {}
        for phase in RunningPhase:
            count = np.sum(self.phases == phase)
            phase_counts[phase.value] = count
            phase_ratios[phase.value] = count / n if n > 0 else 0.0
            
        return {
            'phases': self.phases,
            'phase_counts': phase_counts,
            'phase_ratios': phase_ratios,
            'dominant_phase': self._get_dominant_phase(),
        }
    
    def _classify_single_window(self, features: Dict[str, float]) -> RunningPhase:
        """根据特征判断单个窗口的运行阶段（量化标准）
        
        启动阶段：电流突增率 > X A/s 且持续 < Y 秒
        空载阶段：电流基线 < Z A 且转速稳定 < 10 rpm
        带载阶段：电流在 [1.5, 6] A 且转速 >= 30 rpm
        稳定阶段：电流标准差 < 0.5A 且在 [2, 6] A 内
        """
        mean_current = features['mean_current']
        std_current = features['std_current']
        trend = features['trend']
        mean_speed = features['mean_speed']
        
        # 优先级1：空载判断
        # 空载量化标准：电流均值 < 1.5A 且 转速 < 10 rpm
        if mean_current < CONFIG['phase_idle_current_max'] and mean_speed < CONFIG['phase_idle_speed_max']:
            return RunningPhase.IDLE
            
        # 优先级2：启动判断
        # 启动量化标准：电流突增率 > 0.5 A/s（窗口内线性回归斜率）
        # 且当前电流处于从低到高的变化过程中
        if (trend > CONFIG['phase_startup_current_rise_rate'] and 
            mean_current < CONFIG['phase_loaded_current_max']):
            return RunningPhase.STARTUP
            
        # 优先级3：稳定运行判断
        # 稳定量化标准：电流波动小（std < 0.5A），在 [2, 6] A 范围内
        # 且转速正常（> 30 rpm）
        if (std_current < CONFIG['phase_stable_std_max'] and 
            CONFIG['phase_stable_mean_min'] <= mean_current <= CONFIG['phase_stable_mean_max'] and
            mean_speed >= CONFIG['phase_loaded_speed_min']):
            return RunningPhase.STABLE
            
        # 优先级4：带载判断
        # 带载量化标准：电流在 [1.5, 6] A 范围内，转速正常
        if (CONFIG['phase_loaded_current_min'] <= mean_current <= CONFIG['phase_loaded_current_max'] and 
            mean_speed >= CONFIG['phase_loaded_speed_min']):
            return RunningPhase.LOADED
            
        # 默认返回带载（电流较高但不够稳定的过渡状态）
        return RunningPhase.LOADED
    
    def _smooth_phases(self, phases: np.ndarray, min_duration: int = 5) -> np.ndarray:
        """平滑阶段序列，消除短暂毛刺"""
        n = len(phases)
        if n == 0:
            return phases
            
        smoothed = phases.copy()
        
        # 消除孤立点
        for i in range(1, n - 1):
            if phases[i] != phases[i - 1] and phases[i] != phases[i + 1]:
                smoothed[i] = phases[i - 1]
                
        # 合并过短的阶段
        i = 0
        while i < n:
            j = i
            while j < n and smoothed[j] == smoothed[i]:
                j += 1
            duration = j - i
            if duration < min_duration and j < n:
                # 短阶段合并到相邻阶段
                if i > 0:
                    smoothed[i:j] = smoothed[i - 1]
                elif j < n:
                    smoothed[i:j] = smoothed[j]
            i = j
            
        return smoothed
    
    def _get_dominant_phase(self) -> RunningPhase:
        """获取主导阶段（手动统计，避免Enum排序问题）"""
        if len(self.phases) == 0:
            return RunningPhase.UNKNOWN
        
        # 手动统计各阶段出现次数
        phase_counts = {}
        for p in self.phases:
            phase_counts[p] = phase_counts.get(p, 0) + 1
        
        # 返回出现次数最多的阶段
        return max(phase_counts.items(), key=lambda x: x[1])[0]


# ==================== 分阶段检测器 ====================

class PhaseBasedDetector:
    """基于运行阶段的分治检测器
    
    根据识别出的运行阶段，自动选择对应的检测策略和阈值。
    """
    
    def __init__(self, phase: RunningPhase, phase_config: PhaseConfig):
        self.phase = phase
        self.config = phase_config
        self.phase_name = phase.value
        
    def detect(self, current_values: np.ndarray, time_index: pd.DatetimeIndex, 
               instance_name: str, speed_avg: Optional[float] = None,
               cleaned_values: Optional[np.ndarray] = None,
               normalized_values: Optional[np.ndarray] = None) -> List[Dict]:
        """执行分阶段检测（含清洗与归一化）
        
        Args:
            current_values: 原始电流序列
            time_index: 时间索引
            instance_name: 辊道名称
            speed_avg: 平均转速（可选）
            cleaned_values: 清洗后的电流序列（可选，若已在外部清洗）
            normalized_values: 归一化后的Z分数序列（可选，若已在外部归一化）
            
        Returns:
            检测结果列表
        """
        logger.info(f"[{instance_name}] 当前阶段: {self.phase_name}, 使用{self.phase_name}阶段检测策略")
        
        # 使用清洗后的数据（如果提供）
        data = cleaned_values if cleaned_values is not None else current_values
        # 使用归一化后的数据（如果提供）
        norm_data = normalized_values if normalized_values is not None else data
        
        detection_results = []
        
        # 1. IQR 粗筛（使用归一化数据）
        iqr_anomalies, iqr_lower, iqr_upper = self._detect_iqr(norm_data)
        logger.debug(f"[{instance_name}] {self.phase_name} IQR阈值: [{iqr_lower:.2f}, {iqr_upper:.2f}]")
        
        # 2. 残差检测（使用归一化数据）
        residual_anomalies, residuals, res_threshold = self._detect_residual(norm_data)
        
        # 3. 波动率检测（使用归一化数据）
        volatility_anomalies, volatilities, vol_threshold = self._detect_volatility(norm_data)
        
        # 4. 0值异常检测（使用原始数据，阈值由阶段配置决定）
        zero_anomalies = self._detect_zero(data)
        
        # 5. 高值异常检测（使用原始数据，阈值由阶段配置决定）
        high_value_anomalies = self._detect_high(data)
        
        # 合并异常信号
        if np.sum(zero_anomalies) > 0:
            combined = (iqr_anomalies & residual_anomalies & volatility_anomalies) | zero_anomalies | high_value_anomalies
        else:
            combined = (iqr_anomalies & residual_anomalies & volatility_anomalies) | high_value_anomalies
        
        # 6. 孤立森林复核（使用归一化数据）
        if_anomalies = self._detect_isolation_forest(norm_data)
        
        # 7. 综合最终结果
        final_anomalies = np.zeros(len(data), dtype=bool)
        for i in range(len(data)):
            if zero_anomalies[i]:
                final_anomalies[i] = True
            elif combined[i]:
                final_anomalies[i] = if_anomalies[i]
        
        
        # 8. 自编码器补充检测（阶段化参数）
        if self.config.ae_enabled and HAS_PYTORCH:
            try:
                ae_anomalies, ae_mse = self._autoencoder_detect(current_values)
                final_anomalies = final_anomalies | ae_anomalies
            except Exception as e:
                logger.warning(f"[{instance_name}] 自编码器检测失败: {e}")
        
        # 保留0值异常位置
        zero_positions = np.where(zero_anomalies)[0]
        final_anomalies = self._apply_time_context(final_anomalies)
        final_anomalies[zero_positions] = True
        
        # 生成告警
        detection_results.extend(self._generate_alerts(
            current_values, time_index, zero_anomalies, final_anomalies, 
            high_value_anomalies, speed_avg
        ))
        
        return detection_results
    
    def _detect_iqr(self, data: np.ndarray) -> Tuple[np.ndarray, float, float]:
        """阶段化IQR检测"""
        factor = self.config.iqr_factor
        Q1, Q3 = np.percentile(data, 25), np.percentile(data, 75)
        IQR = Q3 - Q1
        lower_bound, upper_bound = Q1 - factor * IQR, Q3 + factor * IQR
        return (data < lower_bound) | (data > upper_bound), lower_bound, upper_bound
    
    def _detect_residual(self, data: np.ndarray) -> Tuple[np.ndarray, np.ndarray, float]:
        """阶段化残差检测"""
        window_size = self.config.residual_window
        percentile = self.config.residual_percentile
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
    
    def _detect_volatility(self, data: np.ndarray) -> Tuple[np.ndarray, np.ndarray, float]:
        """阶段化波动率检测"""
        window_size = self.config.volatility_window
        percentile = self.config.volatility_percentile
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
    
    def _detect_zero(self, data: np.ndarray) -> np.ndarray:
        """阶段化0值检测"""
        zero_threshold = self.config.zero_threshold
        min_duration = self.config.zero_min_duration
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
                    anomalies[i:j] = True
                i = j
            else:
                i += 1
        return anomalies
    
    def _detect_high(self, data: np.ndarray) -> np.ndarray:
        """阶段化高值检测"""
        high_threshold = self.config.high_threshold
        high_min = self.config.high_min_duration
        anomalies = np.zeros(len(data), dtype=bool)
        i = 0
        while i < len(data):
            if data[i] > high_threshold:
                j = i
                while j < len(data) and data[j] > high_threshold:
                    j += 1
                if (j - i) >= high_min:
                    anomalies[i:j] = True
                i = j
            else:
                i += 1
        return anomalies
    
    def _detect_isolation_forest(self, data: np.ndarray) -> np.ndarray:
        """阶段化孤立森林检测"""
        data_reshaped = data.reshape(-1, 1)
        if_model = IsolationForest(
            n_estimators=self.config.if_n_estimators, 
            contamination='auto', 
            random_state=42
        )
        if_model.fit(data_reshaped)
        if_scores = -if_model.score_samples(data_reshaped)
        if_threshold = np.percentile(if_scores, self.config.if_percentile)
        return if_scores > if_threshold
    
    def _autoencoder_detect(self, current_values: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        """阶段化自编码器检测"""
        window_size = 20
        n = len(current_values)
        if n < window_size:
            return np.zeros(n, dtype=bool), np.zeros(n)
            
        # 构建窗口数据
        windows = []
        for i in range(n - window_size + 1):
            window = current_values[i:i + window_size]
            windows.append(window)
        windows = np.array(windows)
        
        # 归一化
        min_val, max_val = np.min(windows), np.max(windows)
        if max_val - min_val < 1e-6:
            return np.zeros(n, dtype=bool), np.zeros(n)
        windows_norm = (windows - min_val) / (max_val - min_val)
        
        # 转换为tensor
        X_tensor = torch.FloatTensor(windows_norm)
        
        # 简单的自编码器
        class SimpleAutoencoder(nn.Module):
            def __init__(self, input_dim):
                super().__init__()
                self.encoder = nn.Sequential(
                    nn.Linear(input_dim, 10),
                    nn.ReLU(),
                    nn.Linear(10, 5),
                )
                self.decoder = nn.Sequential(
                    nn.Linear(5, 10),
                    nn.ReLU(),
                    nn.Linear(10, input_dim),
                )
            def forward(self, x):
                encoded = self.encoder(x)
                decoded = self.decoder(encoded)
                return decoded
        
        model = SimpleAutoencoder(window_size)
        optimizer = optim.Adam(model.parameters(), lr=0.001)
        criterion = nn.MSELoss()
        
        # 训练
        model.train()
        for epoch in range(self.config.ae_epochs):
            optimizer.zero_grad()
            pred = model(X_tensor)
            loss = criterion(pred, X_tensor)
            loss.backward()
            optimizer.step()
        
        # 检测
        model.eval()
        with torch.no_grad():
            pred = model(X_tensor)
            mse = torch.mean((pred - X_tensor) ** 2, dim=1).numpy()
        
        # 扩展回原始长度
        full_mse = np.zeros(n)
        for i in range(len(mse)):
            full_mse[i:i + window_size] = np.maximum(
                full_mse[i:i + window_size], 
                np.full(min(window_size, n - i), mse[i])
            )
        
        threshold = np.percentile(full_mse, self.config.ae_percentile)
        return full_mse > threshold, full_mse
    
    def _apply_time_context(self, anomalies: np.ndarray) -> np.ndarray:
        """应用时间上下文约束"""
        k = self.config.context_k
        constrained = np.copy(anomalies)
        n = len(anomalies)
        for i in range(n):
            start = max(0, i - k)
            end = min(n, i + k + 1)
            if not np.any(anomalies[start:end]):
                constrained[i] = False
        return constrained
    
    def _generate_alerts(self, current_values: np.ndarray, time_index: pd.DatetimeIndex,
                         zero_anomalies: np.ndarray, final_anomalies: np.ndarray,
                         high_value_anomalies: np.ndarray, speed_avg: Optional[float]) -> List[Dict]:
        """生成告警"""
        detection_results = []
        
        # 跳闸报警
        i = 0
        while i < len(current_values):
            if zero_anomalies[i] and final_anomalies[i]:
                j = i
                while j < len(current_values) and zero_anomalies[j] and final_anomalies[j]:
                    j += 1
                duration = j - i
                if duration >= self.config.zero_min_duration:
                    alert_type = '严重跳闸报警' if duration >= self.config.zero_severe_duration else '跳闸报警'
                    detection_results.append({
                        'start_idx': i, 'end_idx': j - 1,
                        'start_time': time_index[i], 'end_time': time_index[j - 1],
                        'duration': (time_index[j - 1] - time_index[i]).total_seconds(),
                        'alert_type': alert_type,
                        'phase': self.phase_name,
                    })
                i = j
            else:
                i += 1
        
        # 卡阻报警（阶段化转速辅助判断）
        skip_block = False
        if speed_avg is not None and speed_avg < 20 and self.phase != RunningPhase.STARTUP:
            logger.info(f"转速较低({speed_avg:.2f})，降低卡阻检测灵敏度")
            skip_block = True
        
        i = 0
        while i < len(current_values):
            if high_value_anomalies[i] and final_anomalies[i]:
                j = i
                while j < len(current_values) and high_value_anomalies[j] and final_anomalies[j]:
                    j += 1
                if (j - i) >= self.config.block_min_duration:
                    if skip_block:
                        logger.info(f"检测到高电流但转速低({speed_avg:.2f})，跳过卡阻报警")
                    else:
                        detection_results.append({
                            'start_idx': i, 'end_idx': j - 1,
                            'start_time': time_index[i], 'end_time': time_index[j - 1],
                            'duration': (time_index[j - 1] - time_index[i]).total_seconds(),
                            'alert_type': '卡阻报警',
                            'phase': self.phase_name,
                        })
                i = j
            else:
                i += 1
        
        return detection_results


# ==================== v3 兼容函数 ====================

def detect_anomalies_iqr(data, factor=None):
    """v3兼容：IQR异常检测"""
    factor = factor or CONFIG['iqr_factor']
    Q1, Q3 = np.percentile(data, 25), np.percentile(data, 75)
    IQR = Q3 - Q1
    lower_bound, upper_bound = Q1 - factor * IQR, Q3 + factor * IQR
    return (data < lower_bound) | (data > upper_bound), lower_bound, upper_bound

def detect_anomalies_residual(data, window_size=None, percentile=None):
    """v3兼容：残差检测"""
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
    """v3兼容：波动率检测"""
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
    """v3兼容：0值异常检测"""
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
    """v3兼容：时间上下文约束"""
    k = k or CONFIG['context_k']
    constrained = np.copy(anomalies)
    n = len(anomalies)
    for i in range(n):
        start = max(0, i - k)
        end = min(n, i + k + 1)
        if not np.any(anomalies[start:end]):
            constrained[i] = False
    return constrained


# ==================== 数据加载（v3兼容） ====================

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
                # 跳过转速点位（GDMC以ZS结尾）和空attr_id
                if instance_name and attr_id and not gdmc.endswith('ZS'):
                    device_map[attr_id] = instance_name
                    attr_ids.append(int(attr_id))

        if not attr_ids:
            logger.error("CSV文件中没有找到有效的设备信息")
            return {}
        logger.info(f'读取到 {len(attr_ids)} 个点位ID')

        api_url = "https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/samplingQuery?appKey=240622160158015900001"
        payload = {"attrIds": attr_ids, "startTime": str(start_time), "endTime": str(end_time)}
        logger.info(f'从API获取数据，时间范围: {start_time} - {end_time}')
        response = requests.post(api_url, json=payload, timeout=60)
        if response.status_code != 200:
            logger.error(f"API请求失败: {response.status_code}")
            return {}

        data = response.json()
        if data.get('code') != 200:
            logger.error(f"API返回错误: {data.get('message', '未知错误')}")
            return {}

        # 解析数据
        current_data = {}
        for item in data.get('data', []):
            attr_id = str(item.get('attrId'))
            if attr_id not in device_map:
                continue
            instance_name = device_map[attr_id]
            values = item.get('values', [])
            if not values:
                continue

            timestamps = []
            current_values = []
            for v in values:
                try:
                    ts = datetime.datetime.fromtimestamp(v['timestamp'] / 1000)
                    val = float(v['value'])
                    if not np.isnan(val):
                        timestamps.append(ts)
                        current_values.append(val)
                except (KeyError, ValueError, TypeError):
                    continue

            if timestamps:
                df = pd.DataFrame({'timestamp': timestamps, 'current': current_values})
                df = df.set_index('timestamp').sort_index()
                current_data[instance_name] = df

        logger.info(f'成功获取 {len(current_data)} 个辊道的电流数据')
        return current_data

    except Exception as e:
        logger.error(f"加载电流数据失败: {e}")
        return {}


def load_speed_data_from_api(csv_path, start_time, end_time):
    """加载转速数据（GDMC以ZS结尾的点位）"""
    try:
        device_map = {}
        attr_ids = []
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                instance_name = row.get('instance_name')
                attr_id = row.get('attr_id')
                gdmc = row.get('GDMC', '')
                # 只取转速点位
                if instance_name and attr_id and gdmc.endswith('ZS'):
                    # 使用组名作为key
                    group_name = gdmc.rstrip('ZS')
                    device_map[attr_id] = group_name
                    attr_ids.append(int(attr_id))

        if not attr_ids:
            return {}

        api_url = "https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/samplingQuery?appKey=240622160158015900001"
        payload = {"attrIds": attr_ids, "startTime": str(start_time), "endTime": str(end_time)}
        response = requests.post(api_url, json=payload, timeout=60)
        if response.status_code != 200:
            return {}

        data = response.json()
        if data.get('code') != 200:
            return {}

        speed_data = {}
        for item in data.get('data', []):
            attr_id = str(item.get('attrId'))
            if attr_id not in device_map:
                continue
            group_name = device_map[attr_id]
            values = item.get('values', [])
            if not values:
                continue

            timestamps = []
            speed_values = []
            for v in values:
                try:
                    ts = datetime.datetime.fromtimestamp(v['timestamp'] / 1000)
                    val = float(v['value'])
                    if not np.isnan(val):
                        timestamps.append(ts)
                        speed_values.append(val)
                except (KeyError, ValueError, TypeError):
                    continue

            if timestamps:
                df = pd.DataFrame({'timestamp': timestamps, 'speed': speed_values})
                df = df.set_index('timestamp').sort_index()
                speed_data[group_name] = df

        return speed_data

    except Exception as e:
        logger.warning(f"加载转速数据失败: {e}")
        return {}


# ==================== 状态提取器（v3兼容） ====================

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
                    np.mean(segment),
                    np.std(segment),
                    np.percentile(segment, 10),
                    np.percentile(segment, 90),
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
            'stopped': int(stopped_count),
            'running': int(total_count - stopped_count),
            'total': int(total_count),
            'stop_ratio': float(stop_ratio),
            'cluster_means': cluster_means,
            'min_cluster_mean': float(min_cluster_mean),
            'stopped_cluster_id': int(stopped_cluster),
        }
        logger.info(f'运行状态聚类: 停机段={stopped_count}, 运行段={total_count - stopped_count}, '
                     f'停机比例={stop_ratio:.2f}, 各簇均值={[f"{m:.2f}" for m in cluster_means]}, '
                     f'最低簇均值={min_cluster_mean:.2f}A, 停机阈值={CONFIG["stop_state_current"]}A')
        return state_info


# ==================== 共性问题分析（v3兼容） ====================

def analyze_common_issues(detection_results, total_rollers):
    """分析共性问题"""
    common_issues_list = []
    alerts_by_type = {}
    for instance_name, alerts in detection_results.items():
        for alert in alerts:
            alert_type = alert['alert_type']
            if alert_type not in alerts_by_type:
                alerts_by_type[alert_type] = []
            alerts_by_type[alert_type].append({
                'instance_name': instance_name,
                **alert
            })

    for alert_type, alerts in alerts_by_type.items():
        if len(alerts) < 2:
            continue

        # 按时间排序
        alerts.sort(key=lambda x: x['start_time'])
        clusters = []
        current_cluster = [alerts[0]]
        for alert in alerts[1:]:
            time_diff = (alert['start_time'] - current_cluster[-1]['start_time']).total_seconds()
            if time_diff <= CONFIG['common_time_diff']:
                current_cluster.append(alert)
            else:
                clusters.append(current_cluster)
                current_cluster = [alert]
        clusters.append(current_cluster)

        for cluster in clusters:
            ratio = len(cluster) / total_rollers if total_rollers > 0 else 0
            if ratio >= CONFIG['common_ratio']:
                start_times = [a['start_time'] for a in cluster]
                end_times = [a['end_time'] for a in cluster]
                common_issues_list.append({
                    'issue_type': alert_type,
                    'affected_rollers': len(cluster),
                    'start_time': min(start_times),
                    'end_time': max(end_times),
                    'duration': (max(end_times) - min(start_times)).total_seconds(),
                    'ratio': ratio,
                })

    return common_issues_list


# ==================== 数据库连接（v3兼容） ====================

class DBConnector:
    """数据库连接器"""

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


# ==================== v4 核心：带阶段识别的完整检测函数 ====================

def full_detection(df, instance_name, speed_avg=None, group_avg_values=None):
    """v4 分阶段完整异常检测（与 v3 接口完全兼容）
    
    检测流程：
    1. 数据清洗（启动冲击、传感器跳变剔除）
    2. 阶段识别（空载/启动/带载/稳定）
    3. 动态归一化（基于阶段计算基线）
    4. 分阶段检测（使用归一化数据）
    
    Args:
        df: DataFrame with 'current' column
        instance_name: 辊道名称
        speed_avg: 平均转速（可选）
        group_avg_values: 组平均值（可选）
        
    Returns:
        List[Dict]: 检测结果列表
    """
    detection_results = []
    time_index = df.index
    current_values = df['current'].values
    
    # ===== 步骤1：非稳态数据清洗 =====
    # 获取转速序列
    speed_values = None
    if 'speed' in df.columns:
        speed_values = df['speed'].values
    elif speed_avg is not None:
        speed_values = np.full(len(current_values), speed_avg)
    
    cleaner = DataCleaner(sampling_interval=1.0)
    clean_result = cleaner.clean(current_values, speed_values)
    cleaned_values = clean_result['cleaned_values']
    
    removed_count = clean_result['removed_count']
    if removed_count > 0:
        logger.info(f"[{instance_name}] 数据清洗：剔除 {removed_count} 个异常点 "
                     f"(启动冲击={np.sum(clean_result['startup_mask'])}, "
                     f"传感器跳变={np.sum(clean_result['jump_mask'])})")
    
    # 检查清洗后有效数据比例
    valid_ratio = 1.0 - (removed_count / len(current_values)) if len(current_values) > 0 else 0
    if valid_ratio < CONFIG['clean_min_valid_ratio']:
        logger.warning(f"[{instance_name}] 清洗后有效数据比例仅 {valid_ratio:.1%}，跳过检测")
        return detection_results
    
    # ===== 步骤2：运行阶段识别（基于清洗后数据） =====
    phase_identifier = PhaseIdentifier(cleaned_values, speed_values)
    phase_info = phase_identifier.identify_phases(window_size=60)
    
    dominant_phase = phase_info['dominant_phase']
    phase_counts = phase_info['phase_counts']
    phase_ratios = phase_info['phase_ratios']
    
    logger.info(f"[{instance_name}] 阶段分布: " + 
                 ", ".join([f"{k}={v:.1%}" for k, v in phase_ratios.items() if v > 0]) +
                 f", 主导阶段: {dominant_phase.value}")
    
    # ===== 步骤3：动态归一化（基于识别出的阶段） =====
    normalizer = DynamicNormalizer(
        window_size=CONFIG['norm_baseline_window'],
        method=CONFIG['norm_baseline_method']
    )
    norm_result = normalizer.normalize(cleaned_values, phase_identifier.phases)
    normalized_values = norm_result['normalized_values']
    
    logger.info(f"[{instance_name}] 动态归一化: 基线范围 [{norm_result['baselines'].min():.2f}, "
                 f"{norm_result['baselines'].max():.2f}], "
                 f"Z分数范围 [{normalized_values.min():.2f}, {normalized_values.max():.2f}]")
    
    # ===== 步骤4：分阶段检测 =====
    # 获取对应阶段的检测配置
    phase_config = PHASE_CONFIGS.get(dominant_phase, PHASE_CONFIGS[RunningPhase.LOADED])
    
    # 创建分阶段检测器
    detector = PhaseBasedDetector(dominant_phase, phase_config)
    
    # 执行检测（传入清洗和归一化后的数据）
    detection_results = detector.detect(
        current_values, time_index, instance_name, speed_avg,
        cleaned_values=cleaned_values,
        normalized_values=normalized_values
    )
    
    # 添加阶段信息和归一化信息到结果
    for result in detection_results:
        result['dominant_phase'] = dominant_phase.value
        result['phase_ratios'] = {k: v for k, v in phase_ratios.items() if v > 0}
        result['cleaned_removed'] = removed_count
        result['z_score_max'] = float(normalized_values.max()) if len(normalized_values) > 0 else 0.0
        result['z_score_min'] = float(normalized_values.min()) if len(normalized_values) > 0 else 0.0
    
    return detection_results


# ==================== v4 主检测函数（与 v3 接口兼容） ====================

def run_detection(db_connector=None):
    """执行一次异常检测（v4 分阶段策略）"""
    try:
        logger.info("=" * 60)
        logger.info("开始执行异常检测 v4（分阶段策略）")
        logger.info("=" * 60)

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
                if avg_speed < 5:
                    logger.info(f'组 {group_name} 转速≈0，判定为停机状态')
        else:
            logger.warning('未获取到转速数据，将仅使用电流数据检测')

        # 运行状态聚类
        extractor = StateExtractor(current_data, interval=60)
        state_info = extractor.classify_states()
        if state_info['stop_ratio'] >= CONFIG['stop_state_ratio']:
            logger.info(f'检测到停棍状态（停机比例 {state_info["stop_ratio"]:.2f} >= {CONFIG["stop_state_ratio"]}），跳过检测')
            return

        # v4: 统计各阶段分布
        logger.info("v4 运行阶段统计:")
        total_phase_counts = {}
        for name, df in current_data.items():
            speed_values = None
            group_name = instance_group_map.get(name, '')
            if group_name and group_name in speed_data:
                speed_values = speed_data[group_name]['speed'].values
            
            identifier = PhaseIdentifier(df['current'].values, speed_values)
            info = identifier.identify_phases(window_size=60)
            for phase_name, ratio in info['phase_ratios'].items():
                if ratio > 0:
                    total_phase_counts[phase_name] = total_phase_counts.get(phase_name, 0) + ratio
        
        for phase_name, total in total_phase_counts.items():
            avg_ratio = total / len(current_data)
            logger.info(f"  {phase_name}: {avg_ratio:.1%}")

        # 并行检测（带阶段识别）
        def process_roller(name, df):
            group_name = instance_group_map.get(name, '')
            speed_avg = None
            if group_name and group_name in speed_data:
                speed_avg = speed_data[group_name]['speed'].mean()
                if speed_avg < 5:
                    logger.info(f'{name} 所属组 {group_name} 转速≈0({speed_avg:.2f})，跳过检测（正常停机）')
                    return name, []
            alerts = full_detection(df, name, speed_avg)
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

        # 共性问题分析
        common_issues_list = analyze_common_issues(all_results, len(current_data))

        # 汇总
        total_alerts = total_trip = total_severe_trip = total_block = 0
        for alerts in all_results.values():
            total_alerts += len(alerts)
            for a in alerts:
                if a['alert_type'] == '跳闸报警':
                    total_trip += 1
                elif a['alert_type'] == '严重跳闸报警':
                    total_severe_trip += 1
                elif a['alert_type'] == '卡阻报警':
                    total_block += 1

        logger.info(f'总告警: {total_alerts} | 跳闸: {total_trip} | 严重跳闸: {total_severe_trip} | 卡阻: {total_block}')
        if common_issues_list:
            for ci in common_issues_list:
                logger.info(f'共性问题: {ci["issue_type"]}，影响 {ci["affected_rollers"]} 个辊道，持续 {ci["duration"]:.1f}s')

        # 数据库写入
        if db_connector:
            logger.info('正在将非共性问题告警写入数据库...')
            inserted = skipped = 0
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
                        continue

                    if db_connector.check_recent_alert(instance_name, alert['alert_type']):
                        skipped += 1
                        continue

                    alert_time = datetime.datetime.now()
                    if '跳闸' in alert['alert_type']:
                        desc = f"{instance_name} 检测到{alert['alert_type']}，电流小于{CONFIG['zero_threshold']}A，持续 {alert['duration']:.1f} 秒 [阶段: {alert.get('dominant_phase', '未知')}]"
                    else:
                        desc = f"{instance_name} 检测到{alert['alert_type']}，电流大于{CONFIG['high_threshold']}A，持续 {alert['duration']:.1f} 秒 [阶段: {alert.get('dominant_phase', '未知')}]"

                    aid = db_connector.insert_alert(instance_name, alert['alert_type'], alert_time,
                                                     alert['start_time'], alert['end_time'], alert['duration'], desc)
                    if aid:
                        inserted += 1
                        logger.info(f"已写入: {instance_name} [{alert['alert_type']}], 持续 {alert['duration']:.1f}s [阶段: {alert.get('dominant_phase', '未知')}]")

            logger.info(f'数据库写入: 新增 {inserted} 条, 去重跳过 {skipped} 条')

    except Exception as e:
        logger.error(f"程序运行出错: {e}")
        import traceback
        logger.error(traceback.format_exc())


# ==================== 主函数 ====================

def main():
    logger.info("=" * 60)
    logger.info("启动异常检测 v4（运行阶段分治策略）")
    logger.info(f"执行周期: 每{CONFIG['interval_seconds']}秒 | 窗口: {CONFIG['window_minutes']}分钟")
    logger.info(f"自编码器: {'启用' if CONFIG['ae_enabled'] and HAS_PYTORCH else '未启用/PyTorch不可用'}")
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
