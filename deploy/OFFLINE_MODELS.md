# Ollama 离线模型包导入说明

> 适用于无外网服务器 10.51.190.71（Ollama 0.34.0，`OLLAMA_MODELS=/usr/share/ollama/.ollama/models`）。

## 1. 包与兼容性

| 模型 | 本地型号 | 大小 | 架构 | 最低 Ollama | 服务器 0.34.0 可用 |
|---|---|---|---|---|---|
| `lfm2.5:8b`（Liquid AI，MoE 8.5B/A1B） | Q4_K_M | 5.2 GB | lfm2moe | 0.30.0 | 是 |
| `gemma4:e2b`（Google） | Q4_K_M | 4.6 GB | gemma4 | 0.30.9 | 是 |

离线包路径（本地）：`D:\ollama-offline\ollama-models-lfm2.5-8b_gemma4-e2b.tar`（9.07 GB，只含 `blobs/` 与 `manifests/`，不含 `metadata/`）。

> 注：`mimo-v2.6:9b` 在 Ollama 0.34.2 客户端 pull 时报 `not found`，需更新 Ollama 后才可能支持，暂未打包。

## 2. 制作离线包（在有外网的机器上）

```powershell
# 指定独立模型目录，避免污染本机默认目录
$env:OLLAMA_MODELS='D:\ollama-offline\models'
Start-Process ollama -ArgumentList "serve" -WindowStyle Hidden
ollama pull lfm2.5:8b
ollama pull gemma4:e2b
# 核对最低版本（requires 字段）
ollama show lfm2.5:8b | Select-String requires
# 打 tar：只打包 blobs 与 manifests
python -c "import tarfile,os; tf=tarfile.open(r'D:\ollama-offline\bundle.tar','w'); tf.add(r'D:\ollama-offline\models\blobs','blobs'); tf.add(r'D:\ollama-offline\models\manifests','manifests'); tf.close()"
```

## 3. 导入服务器

**流式导入（推荐，比 sftp 快约 3 倍）**：本地把 tar 通过 SSH 通道直接灌给服务器 `tar -x`，边传边解包：

```bash
# 服务器端命令（由本地脚本通过 exec_command 触发）：
tar -x -C /usr/share/ollama/.ollama/models && chown -R ollama:ollama /usr/share/ollama/.ollama/models
```

导入后无需重启 ollama，直接验证：

```bash
ollama list                       # 应出现 lfm2.5:8b / gemma4:e2b
ollama show lfm2.5:8b | head -12  # 看 architecture / requires
```

## 4. 踩坑记录

- `sftp.put` 实测只有 ~1.5 MB/s（32KB 分块往返受限）；改为 SSH 通道流式 `tar -x` 提升到 ~4.7 MB/s。
- `tar.exe` 在本机 PowerShell 中不在 PATH，用 Python `tarfile` 代替。
- 导入时**不要**复制 `metadata/` 目录（本机节点元数据，会冲突）；只复制 `blobs/` 和 `manifests/`。
- `ollama list` 若看不到新模型，检查属主是否为 `ollama:ollama`、目录是否在 `OLLAMA_MODELS` 下。
