"""
自监督对比学习模型定义（TS-TCC 架构变体）

包含三个核心组件：
1. TemporalBackbone：时序特征提取器（Conv1d + BiLSTM）
2. ContrastiveHead：对比学习投影头（仅预训练时使用）
3. ReconstructionHead：重构头（在线异常检测时使用）

设计目标：
- 替代 comprehensive_detection_v5.py 中的 RollerAutoencoder
- 离线预训练学习通用时序表征，在线推理冻结参数
- Conv1d 捕捉局部波形（尖峰/台阶），BiLSTM 捕捉趋势和周期性
"""
import torch
import torch.nn as nn


class TemporalBackbone(nn.Module):
    """时序特征提取器

    架构：1D 卷积（局部模式）→ 双向 LSTM（时序依赖）→ 全局池化

    输入：(batch, seq_len) 的 1D 电流序列
    输出：(batch, embed_dim * 2) 的特征向量（双向 LSTM 拼接）
    """

    def __init__(self, input_dim=60, embed_dim=64):
        super().__init__()
        self.input_dim = input_dim

        # 1D 卷积：捕捉局部波形特征（尖峰、台阶、振荡）
        self.conv = nn.Sequential(
            nn.Conv1d(1, 16, kernel_size=5, padding=2),
            nn.BatchNorm1d(16),
            nn.ReLU(inplace=True),
            nn.Conv1d(16, 32, kernel_size=3, padding=1),
            nn.BatchNorm1d(32),
            nn.ReLU(inplace=True),
        )

        # 双向 LSTM：捕捉时序依赖和趋势
        self.lstm = nn.LSTM(
            input_size=32,
            hidden_size=embed_dim,
            num_layers=1,
            batch_first=True,
            bidirectional=True,
            dropout=0.0,
        )

        # 全局平均池化：将变长序列压缩为固定维度
        self.pool = nn.AdaptiveAvgPool1d(1)

    def forward(self, x):
        """
        Args:
            x: (batch, seq_len) 归一化后的电流序列

        Returns:
            (batch, embed_dim * 2) 特征向量
        """
        batch_size, seq_len = x.shape

        # Conv1d 期望 (batch, channels, length)
        x_conv = x.unsqueeze(1)  # (batch, 1, seq_len)
        x_conv = self.conv(x_conv)  # (batch, 32, seq_len)

        # LSTM 期望 (batch, length, features)
        x_lstm = x_conv.permute(0, 2, 1)  # (batch, seq_len, 32)
        lstm_out, _ = self.lstm(x_lstm)  # (batch, seq_len, embed_dim * 2)

        # 全局池化 → (batch, embed_dim * 2, 1) → (batch, embed_dim * 2)
        pooled = self.pool(lstm_out.permute(0, 2, 1)).squeeze(-1)
        return pooled


class ContrastiveHead(nn.Module):
    """对比学习投影头（仅预训练时使用）

    将 backbone 的特征投影到低维空间进行对比学习，
    预训练完成后可丢弃。
    """

    def __init__(self, embed_dim=64, proj_dim=32):
        super().__init__()
        self.head = nn.Sequential(
            nn.Linear(embed_dim * 2, embed_dim),
            nn.ReLU(inplace=True),
            nn.Linear(embed_dim, proj_dim),
        )

    def forward(self, x):
        return self.head(x)


class ReconstructionHead(nn.Module):
    """重构头（在线异常检测时使用）

    从 backbone 特征重构原始序列，重构误差作为异常分数之一。
    """

    def __init__(self, embed_dim=64, output_dim=60):
        super().__init__()
        self.decoder = nn.Sequential(
            nn.Linear(embed_dim * 2, 64),
            nn.ReLU(inplace=True),
            nn.Linear(64, output_dim),
        )

    def forward(self, x):
        return self.decoder(x)


class SSLModel(nn.Module):
    """自监督学习完整模型（预训练和推理统一入口）

    预训练时：backbone + contrastive_head
    推理时：backbone + reconstruction_head
    """

    def __init__(self, input_dim=60, embed_dim=64, proj_dim=32):
        super().__init__()
        self.backbone = TemporalBackbone(input_dim=input_dim, embed_dim=embed_dim)
        self.contrastive_head = ContrastiveHead(embed_dim=embed_dim, proj_dim=proj_dim)
        self.reconstruction_head = ReconstructionHead(embed_dim=embed_dim, output_dim=input_dim)
        self.embed_dim = embed_dim
        self.input_dim = input_dim

    def forward_contrastive(self, x1, x2):
        """前向传播（对比学习模式）

        Args:
            x1, x2: (batch, seq_len) 同一序列的两个增强视角

        Returns:
            z1, z2: (batch, proj_dim) 两个视角的投影向量
        """
        f1 = self.backbone(x1)
        f2 = self.backbone(x2)
        z1 = self.contrastive_head(f1)
        z2 = self.contrastive_head(f2)
        return z1, z2

    def forward_reconstruct(self, x):
        """前向传播（重构模式，在线检测使用）

        Args:
            x: (batch, seq_len) 归一化后的电流序列

        Returns:
            features: (batch, embed_dim * 2) backbone 特征
            recon: (batch, seq_len) 重构序列
        """
        features = self.backbone(x)
        recon = self.reconstruction_head(features)
        return features, recon

    def save_for_inference(self, backbone_path, recon_head_path):
        """保存推理所需的模型权重

        Args:
            backbone_path: backbone 权重保存路径
            recon_head_path: 重构头权重保存路径
        """
        torch.save(
            self.backbone.state_dict(),
            backbone_path,
            _use_new_zipfile_serialization=False,
        )
        torch.save(
            self.reconstruction_head.state_dict(),
            recon_head_path,
            _use_new_zipfile_serialization=False,
        )

    @classmethod
    def load_for_inference(cls, backbone_path, recon_head_path,
                           input_dim=60, embed_dim=64):
        """加载推理模型

        Args:
            backbone_path: backbone 权重路径
            recon_head_path: 重构头权重路径
            input_dim: 输入窗口大小
            embed_dim: 嵌入维度

        Returns:
            (backbone, reconstruction_head) 元组，已设为 eval 模式
        """
        backbone = TemporalBackbone(input_dim=input_dim, embed_dim=embed_dim)
        backbone.load_state_dict(torch.load(backbone_path, map_location='cpu'))
        backbone.eval()

        recon_head = ReconstructionHead(embed_dim=embed_dim, output_dim=input_dim)
        recon_head.load_state_dict(torch.load(recon_head_path, map_location='cpu'))
        recon_head.eval()

        return backbone, recon_head
