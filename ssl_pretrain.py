"""
自监督对比学习预训练脚本

从 EHM API 获取历史正常电流数据，通过 NT-Xent 对比损失
预训练 TemporalBackbone，学习通用时序表征。

预训练完成后输出：
- ssl_backbone.pt：backbone 权重
- ssl_recon_head.pt：重构头权重
- ssl_feature_bank.npy：正常样本特征库（用于在线 KNN 异常评分）

用法：
  python ssl_pretrain.py                              # 默认过去 30 天
  python ssl_pretrain.py --days 7                     # 过去 7 天
  python ssl_pretrain.py --days 30 --epochs 100       # 自定义轮数
  python ssl_pretrain.py --incremental                # 增量训练（加载已有权重继续训练）
"""
import os
import sys
import argparse
import datetime
import csv
import time
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import pandas as pd

try:
    import torch
    import torch.nn as nn
    import torch.optim as optim
    from torch.utils.data import Dataset, DataLoader
    HAS_PYTORCH = True
except ImportError:
    HAS_PYTORCH = False
    print('错误：需要 PyTorch，请安装后重试')
    sys.exit(1)

# 添加项目根目录到 path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ssl_model import SSLModel, TemporalBackbone, ReconstructionHead

# ==================== 配置 ====================
CSV_PATH = 'meter_ledger.csv'
API_URL = 'https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/queryByAttrIdsForMap?appKey=240622160158015900001'
API_BATCH_SIZE = 20         # 每批并发请求数（设备维度），减少总请求数
API_SLEEP = 1.0             # 批次间隔秒数（限流）
TIME_SEGMENT_MINUTES = 60   # 时间分段长度（分钟），API 每点每次最多 10000 条，~2条/秒，60分钟≈7200条

WINDOW_SIZE = 60            # 每个样本的序列长度（秒）
WINDOW_STEP = 15            # 滑动窗口步长（秒）
BATCH_SIZE = 128
DEFAULT_EPOCHS = 100
LEARNING_RATE = 1e-3
TEMPERATURE = 0.5           # NT-Xent 温度参数
EMBED_DIM = 64
PROJ_DIM = 32

# 输出路径
BACKBONE_PATH = 'ssl_backbone.pt'
RECON_HEAD_PATH = 'ssl_recon_head.pt'
FEATURE_BANK_PATH = 'ssl_feature_bank.npy'

# 日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('ssl_pretrain.log', encoding='utf-8'),
        logging.StreamHandler(sys.stdout),
    ]
)
logger = logging.getLogger(__name__)


# ==================== 数据增强 ====================

def add_gaussian_noise(x, scale=0.05):
    """添加高斯噪声"""
    noise = np.random.normal(0, scale * np.std(x) + 1e-8, size=x.shape)
    return x + noise


def time_crop_and_resize(x, ratio_range=(0.7, 0.9)):
    """时间裁剪后插值回原长度"""
    n = len(x)
    ratio = np.random.uniform(*ratio_range)
    crop_len = max(int(n * ratio), 4)
    start = np.random.randint(0, n - crop_len + 1)
    cropped = x[start:start + crop_len]
    # 线性插值回原长度
    indices = np.linspace(0, len(cropped) - 1, n)
    return np.interp(indices, np.arange(len(cropped)), cropped)


def amplitude_flip(x):
    """幅度翻转（关于均值对称）"""
    return 2.0 * np.mean(x) - x


def augment_view(x, strength=0.5):
    """生成一个增强视角

    随机选择增强方法组合：
    - 50% 概率加高斯噪声
    - 50% 概率时间裁剪
    - 20% 概率幅度翻转

    Args:
        x: 1D numpy array
        strength: 增强强度系数

    Returns:
        增强后的 1D numpy array（与 x 同长度）
    """
    aug = x.copy()

    if np.random.random() < 0.5:
        aug = add_gaussian_noise(aug, scale=0.05 * strength)
    if np.random.random() < 0.5:
        aug = time_crop_and_resize(aug, ratio_range=(0.7, 0.9))
    if np.random.random() < 0.2:
        aug = amplitude_flip(aug)

    return aug


def augment_pair(x, strength=0.5):
    """为同一序列生成两个不同视角的增强样本"""
    return augment_view(x, strength), augment_view(x, strength)


# ==================== 数据加载 ====================

def load_device_list(csv_path):
    """从 meter_ledger.csv 加载设备列表（排除 ZS 组）"""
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
    return device_map, attr_ids


def fetch_roller_data(device_map, attr_ids, start_time, end_time):
    """分批从 EHM API 获取电流数据（设备分批 + 时间分段）

    API 限制：每个测点每次查询最多返回 10000 条记录。
    数据密度约 2 条/秒/点，因此按 TIME_SEGMENT_MINUTES 分钟分段获取后合并。

    Args:
        device_map: attr_id -> instance_name 映射
        attr_ids: 点位 ID 列表
        start_time: 起始时间戳（毫秒）
        end_time: 结束时间戳（毫秒）

    Returns:
        dict: instance_name -> 1D numpy array（1s 重采样后的电流序列）
    """
    import requests

    # 计算时间分段
    segment_ms = TIME_SEGMENT_MINUTES * 60 * 1000  # 分钟转毫秒
    time_segments = []
    t = start_time
    while t < end_time:
        seg_end = min(t + segment_ms, end_time)
        time_segments.append((t, seg_end))
        t = seg_end

    total_device_batches = (len(attr_ids) + API_BATCH_SIZE - 1) // API_BATCH_SIZE
    total_requests = total_device_batches * len(time_segments)
    logger.info(f'时间分段: {len(time_segments)} 段 '
                 f'(每段 {TIME_SEGMENT_MINUTES} 分钟)')
    logger.info(f'设备分批: {total_device_batches} 批 '
                 f'(每批 {API_BATCH_SIZE} 个点位)')
    logger.info(f'总请求数: {total_requests}')

    # 每个辊道收集所有时间段的数据
    roller_records = {}  # instance_name -> list of (time, current)
    req_count = 0

    for seg_idx, (seg_start, seg_end) in enumerate(time_segments):
        seg_start_dt = datetime.datetime.fromtimestamp(
            seg_start / 1000) + datetime.timedelta(hours=8)
        seg_end_dt = datetime.datetime.fromtimestamp(
            seg_end / 1000) + datetime.timedelta(hours=8)

        for batch_idx in range(0, len(attr_ids), API_BATCH_SIZE):
            batch_ids = attr_ids[batch_idx:batch_idx + API_BATCH_SIZE]
            batch_num = batch_idx // API_BATCH_SIZE + 1
            req_count += 1

            if req_count % 20 == 1 or req_count == total_requests:
                logger.info(
                    f'[请求 {req_count}/{total_requests}] '
                    f'时段 {seg_start_dt.strftime("%m-%d %H:%M")}~'
                    f'{seg_end_dt.strftime("%H:%M")} '
                    f'设备批次 {batch_num}/{total_device_batches}')

            payload = {
                'map': {str(aid): None for aid in batch_ids},
                'startTime': str(int(seg_start)),
                'endTime': str(int(seg_end)),
            }

            try:
                response = requests.post(API_URL, json=payload, timeout=60)
                if response.status_code != 200:
                    logger.warning(f'API 请求失败: {response.status_code}')
                    continue
                data = response.json()
                if str(data.get('code')) != '0':
                    logger.warning(f'API 错误: {data.get("message")}')
                    continue

                sensor_data = data.get('data', {})
                for attr_id, values in sensor_data.items():
                    name = device_map.get(attr_id) or device_map.get(
                        int(attr_id) if attr_id.isdigit() else attr_id
                    )
                    if not name or not isinstance(values, list) or len(values) == 0:
                        continue

                    n = len(values)
                    for i, val in enumerate(values):
                        if val is None:
                            continue
                        ts = seg_start + (seg_end - seg_start) * i / max(n - 1, 1)
                        time_dt = pd.to_datetime(
                            ts / 1000, unit='s'
                        ) + datetime.timedelta(hours=8)
                        try:
                            roller_records.setdefault(name, []).append(
                                (time_dt, float(val))
                            )
                        except (ValueError, TypeError):
                            continue

            except Exception as e:
                logger.warning(f'请求 {req_count} 失败: {e}')

            time.sleep(API_SLEEP)

    # 合并所有时间段的数据，重采样为 1s 序列
    all_data = {}
    for name, records in roller_records.items():
        if not records:
            continue
        df = pd.DataFrame(records, columns=['time', 'current'])
        df = df.drop_duplicates(subset='time').sort_values('time')
        df = df.set_index('time')
        df['current'] = pd.to_numeric(df['current'], errors='coerce')
        df = df.dropna(subset=['current'])
        resampled = df['current'].resample('1s').mean().dropna()
        if len(resampled) > 0:
            all_data[name] = resampled.values

    logger.info(f'获取到 {len(all_data)} 个辊道的数据'
                 f'（总记录数: {sum(len(v) for v in all_data.values())}）')
    return all_data


def filter_normal_segments(roller_data, min_length=None):
    """筛选正常运行时段的电流序列

    过滤规则：
    1. 剔除均值 < 1.0A 的段（停机/空载）
    2. 剔除均值 > 12A 的段（极端异常）
    3. 剔除标准差过大的段（含跳闸/卡阻）
    4. 剔除含大量零值的段

    Args:
        roller_data: instance_name -> 1D numpy array
        min_length: 最短有效序列长度，默认 WINDOW_SIZE

    Returns:
        list of 1D numpy arrays（过滤后的正常序列）
    """
    min_length = min_length or WINDOW_SIZE
    normal_segments = []
    total_candidates = 0
    reject_reasons = {'too_short': 0, 'too_low': 0, 'too_high': 0,
                       'high_var': 0, 'zero_vals': 0}

    for name, current in roller_data.items():
        if len(current) < min_length:
            reject_reasons['too_short'] += 1
            continue

        # 按 WINDOW_SIZE 窗口滑动，筛选正常段
        for i in range(0, len(current) - WINDOW_SIZE + 1, WINDOW_STEP):
            segment = current[i:i + WINDOW_SIZE]
            total_candidates += 1
            seg_mean = np.mean(segment)
            seg_std = np.std(segment)

            # 过滤条件（放宽阈值以适配工业数据）
            if seg_mean < 1.0:           # 停机/空载
                reject_reasons['too_low'] += 1
                continue
            if seg_mean > 12.0:          # 极端高值
                reject_reasons['too_high'] += 1
                continue
            if seg_std > 3.5:            # 波动过大（可能含跳闸/卡阻）
                reject_reasons['high_var'] += 1
                continue
            if np.sum(segment < 0.5) > 5:  # 含大量零值点
                reject_reasons['zero_vals'] += 1
                continue

            normal_segments.append(segment)

    logger.info(f'候选窗口总数: {total_candidates}')
    logger.info(f'筛选出 {len(normal_segments)} 个正常样本窗口')
    if total_candidates > 0:
        logger.info(f'拒绝原因分布: '
                     f'序列过短={reject_reasons["too_short"]}, '
                     f'空载(<1A)={reject_reasons["too_low"]}, '
                     f'过高(>12A)={reject_reasons["too_high"]}, '
                     f'波动大(std>3.5)={reject_reasons["high_var"]}, '
                     f'零值多={reject_reasons["zero_vals"]}')
    return normal_segments


# ==================== Dataset ====================

class RollerTimeSeriesDataset(Dataset):
    """辊道电流时序数据集（对比学习用）

    每个 item 返回同一序列的两个不同增强视角。
    """

    def __init__(self, segments, strength=0.5):
        """
        Args:
            segments: list of 1D numpy arrays（正常电流序列）
            strength: 数据增强强度
        """
        self.segments = segments
        self.strength = strength

    def __len__(self):
        return len(self.segments)

    def __getitem__(self, idx):
        x = self.segments[idx].astype(np.float32)

        # 归一化到 [0, 1]
        x_min, x_max = x.min(), x.max()
        if x_max - x_min < 1e-6:
            x_norm = np.zeros_like(x)
        else:
            x_norm = (x - x_min) / (x_max - x_min + 1e-8)

        # 生成两个增强视角
        x1, x2 = augment_pair(x_norm, self.strength)

        return (
            torch.tensor(x1, dtype=torch.float32),
            torch.tensor(x2, dtype=torch.float32),
        )


# ==================== NT-Xent 损失 ====================

def nt_xent_loss(z_i, z_j, temperature=0.5):
    """Normalized Temperature-scaled Cross Entropy Loss

    Args:
        z_i: (batch, proj_dim) 视角 i 的投影向量
        z_j: (batch, proj_dim) 视角 j 的投影向量
        temperature: 温度参数

    Returns:
        scalar loss
    """
    batch_size = z_i.shape[0]

    # L2 归一化
    z_i = nn.functional.normalize(z_i, dim=1)
    z_j = nn.functional.normalize(z_j, dim=1)

    # 拼接所有表示：[z_i_0, z_i_1, ..., z_j_0, z_j_1, ...]
    z = torch.cat([z_i, z_j], dim=0)  # (2*batch, proj_dim)

    # 计算余弦相似度矩阵
    sim = torch.mm(z, z.t()) / temperature  # (2*batch, 2*batch)

    # 构造正样本对掩码
    # 对于 z_i[k]，正样本是 z_j[k]（偏移 batch）
    # 对于 z_j[k]，正样本是 z_i[k]（偏移 -batch）
    pos_mask = torch.zeros(2 * batch_size, 2 * batch_size, device=z.device)
    for k in range(batch_size):
        pos_mask[k, k + batch_size] = 1.0
        pos_mask[k + batch_size, k] = 1.0

    # 排除自身相似度（对角线）
    mask = torch.eye(2 * batch_size, device=z.device).bool()
    sim.masked_fill_(mask, -1e9)

    # 对每个样本，计算正样本对的 log_softmax 损失
    # logits: sim 矩阵，labels: 正样本索引
    labels = torch.zeros(2 * batch_size, dtype=torch.long, device=z.device)
    for k in range(batch_size):
        labels[k] = k + batch_size
        labels[k + batch_size] = k

    loss = nn.functional.cross_entropy(sim, labels)
    return loss


# ==================== 训练循环 ====================

def train(model, dataloader, epochs, lr, temperature, device,
          patience=15, min_delta=1e-4):
    """对比学习预训练（含早停机制）

    Args:
        model: SSLModel 实例
        dataloader: 训练数据加载器
        epochs: 最大训练轮数
        lr: 学习率
        temperature: NT-Xent 温度参数
        device: torch device
        patience: 早停耐心轮数（连续 N 轮 loss 未改善则停止）
        min_delta: 最小改善幅度（loss 下降 < min_delta 视为未改善）

    Returns:
        loss_history: list of float
    """
    model.train()
    model.to(device)

    optimizer = optim.Adam(model.parameters(), lr=lr, weight_decay=1e-6)
    scheduler = optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)

    total_loss_history = []
    best_loss = float('inf')
    no_improve_count = 0
    best_epoch = 0
    best_state = None  # 最优模型权重快照

    for epoch in range(1, epochs + 1):
        epoch_loss = 0.0
        n_batches = 0

        for x1, x2 in dataloader:
            x1, x2 = x1.to(device), x2.to(device)

            z1, z2 = model.forward_contrastive(x1, x2)
            loss = nt_xent_loss(z1, z2, temperature=temperature)

            optimizer.zero_grad()
            loss.backward()
            optimizer.step()

            epoch_loss += loss.item()
            n_batches += 1

        scheduler.step()
        avg_loss = epoch_loss / max(n_batches, 1)
        total_loss_history.append(avg_loss)

        # 早停检测
        improved = avg_loss < (best_loss - min_delta)
        if improved:
            best_loss = avg_loss
            best_epoch = epoch
            no_improve_count = 0
            # 保存最优权重（内存中）
            best_state = {k: v.clone() for k, v in model.state_dict().items()}
        else:
            no_improve_count += 1

        if epoch % 10 == 0 or epoch == 1 or improved:
            current_lr = optimizer.param_groups[0]['lr']
            improve_flag = ' *' if improved else ''
            logger.info(f'Epoch {epoch}/{epochs} | '
                         f'Loss: {avg_loss:.4f} | '
                         f'Best: {best_loss:.4f} (ep{best_epoch}) | '
                         f'LR: {current_lr:.6f}{improve_flag}')

        # 触发早停
        if no_improve_count >= patience:
            logger.info(f'早停触发：连续 {patience} 轮 loss 未改善 '
                         f'(best={best_loss:.4f} @ epoch {best_epoch})，停止训练')
            break

    # 恢复最优权重
    if best_state is not None:
        model.load_state_dict(best_state)
        logger.info(f'已恢复最优模型权重 (epoch {best_epoch}, '
                     f'loss={best_loss:.4f})')

    return total_loss_history


# ==================== 特征库构建 ====================

def build_feature_bank(model, segments, device, batch_size=256):
    """用正常数据提取特征，构建 KNN 查询库

    Args:
        model: SSLModel 实例（已预训练）
        segments: 正常电流序列列表
        device: torch device
        batch_size: 批处理大小

    Returns:
        numpy array of shape (N, embed_dim * 2)
    """
    model.eval()
    model.to(device)

    all_features = []

    with torch.no_grad():
        for i in range(0, len(segments), batch_size):
            batch_segments = segments[i:i + batch_size]
            batch_tensors = []

            for seg in batch_segments:
                seg_f = seg.astype(np.float32)
                s_min, s_max = seg_f.min(), seg_f.max()
                if s_max - s_min < 1e-6:
                    seg_norm = np.zeros_like(seg_f)
                else:
                    seg_norm = (seg_f - s_min) / (s_max - s_min + 1e-8)
                batch_tensors.append(torch.tensor(seg_norm, dtype=torch.float32))

            batch = torch.stack(batch_tensors).to(device)
            features = model.backbone(batch)  # (batch, embed_dim * 2)
            all_features.append(features.cpu().numpy())

    feature_bank = np.concatenate(all_features, axis=0)
    logger.info(f'特征库构建完成：{feature_bank.shape[0]} 条特征，'
                 f'维度 {feature_bank.shape[1]}')
    return feature_bank


# ==================== 主流程 ====================

def main():
    parser = argparse.ArgumentParser(description='SSL 对比学习预训练')
    parser.add_argument('--days', type=int, default=30,
                         help='获取过去多少天的数据（默认 30）')
    parser.add_argument('--epochs', type=int, default=DEFAULT_EPOCHS,
                         help=f'训练轮数（默认 {DEFAULT_EPOCHS}）')
    parser.add_argument('--batch-size', type=int, default=BATCH_SIZE,
                         help=f'Batch size（默认 {BATCH_SIZE}）')
    parser.add_argument('--patience', type=int, default=15,
                         help='早停耐心轮数，连续 N 轮无改善则停止（默认 15）')
    parser.add_argument('--incremental', action='store_true',
                         help='增量训练：加载已有权重继续训练')
    parser.add_argument('--output-dir', type=str, default='.',
                         help='输出目录（默认当前目录）')
    args = parser.parse_args()

    if not HAS_PYTORCH:
        logger.error('需要 PyTorch，请安装后重试')
        sys.exit(1)

    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    logger.info(f'使用设备: {device}')

    # === 1. 加载数据 ===
    logger.info('=' * 60)
    logger.info('步骤 1：加载历史数据')
    logger.info('=' * 60)

    device_map, attr_ids = load_device_list(CSV_PATH)
    if not attr_ids:
        logger.error(f'无法从 {CSV_PATH} 加载设备列表')
        sys.exit(1)
    logger.info(f'加载到 {len(attr_ids)} 个辊道点位')

    end_time = datetime.datetime.now()
    start_time = end_time - datetime.timedelta(days=args.days)
    start_ts = int(start_time.timestamp() * 1000)
    end_ts = int(end_time.timestamp() * 1000)

    logger.info(f'数据范围: {start_time.strftime("%Y-%m-%d %H:%M")} ~ '
                 f'{end_time.strftime("%Y-%m-%d %H:%M")}')

    roller_data = fetch_roller_data(device_map, attr_ids, start_ts, end_ts)
    if not roller_data:
        logger.error('未获取到任何数据')
        sys.exit(1)
    logger.info(f'获取到 {len(roller_data)} 个辊道的数据')

    # === 2. 筛选正常段 ===
    logger.info('=' * 60)
    logger.info('步骤 2：筛选正常运行时段')
    logger.info('=' * 60)

    normal_segments = filter_normal_segments(roller_data)
    if len(normal_segments) == 0:
        logger.error('未筛选出任何正常样本，无法进行预训练。'
                      '请检查：1) 数据范围是否足够 (--days)；'
                      '2) API 是否返回了有效数据；'
                      '3) 辊道是否处于正常运行状态')
        sys.exit(1)
    if len(normal_segments) < 50:
        logger.warning(f'正常样本仅 {len(normal_segments)} 个，'
                        f'建议增加 --days 参数或检查数据质量')

    # === 3. 构建数据集 ===
    logger.info('=' * 60)
    logger.info('步骤 3：构建训练数据集')
    logger.info('=' * 60)

    dataset = RollerTimeSeriesDataset(normal_segments, strength=0.5)
    # 确保 batch_size 不超过数据集大小
    effective_batch_size = min(args.batch_size, len(dataset))
    dataloader = DataLoader(
        dataset, batch_size=effective_batch_size,
        shuffle=True, drop_last=(len(dataset) > effective_batch_size),
        num_workers=0,
    )
    logger.info(f'数据集大小: {len(dataset)}，'
                 f'Batch: {args.batch_size}，'
                 f'Batches/epoch: {len(dataloader)}')

    # === 4. 初始化/加载模型 ===
    logger.info('=' * 60)
    logger.info('步骤 4：初始化模型')
    logger.info('=' * 60)

    model = SSLModel(
        input_dim=WINDOW_SIZE,
        embed_dim=EMBED_DIM,
        proj_dim=PROJ_DIM,
    )

    backbone_path = os.path.join(args.output_dir, BACKBONE_PATH)
    recon_head_path = os.path.join(args.output_dir, RECON_HEAD_PATH)

    if args.incremental and os.path.exists(backbone_path):
        logger.info(f'加载已有权重（增量训练）: {backbone_path}')
        try:
            model.backbone.load_state_dict(
                torch.load(backbone_path, map_location='cpu')
            )
            model.reconstruction_head.load_state_dict(
                torch.load(recon_head_path, map_location='cpu')
            )
        except Exception as e:
            logger.warning(f'加载权重失败，从头训练: {e}')

    param_count = sum(p.numel() for p in model.parameters())
    logger.info(f'模型参数量: {param_count:,}')

    # === 5. 训练 ===
    logger.info('=' * 60)
    logger.info(f'步骤 5：对比学习预训练（{args.epochs} epochs）')
    logger.info('=' * 60)

    loss_history = train(
        model, dataloader,
        epochs=args.epochs,
        lr=LEARNING_RATE,
        temperature=TEMPERATURE,
        device=device,
        patience=args.patience,
    )
    logger.info(f'训练完成，最终 Loss: {loss_history[-1]:.4f}')

    # === 6. 保存模型 ===
    logger.info('=' * 60)
    logger.info('步骤 6：保存模型和特征库')
    logger.info('=' * 60)

    model.save_for_inference(backbone_path, recon_head_path)
    logger.info(f'Backbone 已保存: {backbone_path}')
    logger.info(f'重构头已保存: {recon_head_path}')

    # === 7. 构建特征库 ===
    feature_bank = build_feature_bank(model, normal_segments, device)
    feature_bank_path = os.path.join(args.output_dir, FEATURE_BANK_PATH)
    np.save(feature_bank_path, feature_bank)
    logger.info(f'特征库已保存: {feature_bank_path}')

    logger.info('=' * 60)
    logger.info('预训练全部完成！')
    logger.info(f'输出文件:')
    logger.info(f'  - {backbone_path}')
    logger.info(f'  - {recon_head_path}')
    logger.info(f'  - {feature_bank_path}')
    logger.info('=' * 60)


if __name__ == '__main__':
    main()
