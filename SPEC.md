# ESP 层冷辊道智能监控系统 — 项目技术规格说明

> **项目名称**：ESP Layer Cooling Roller Monitoring System  
> **版本**：1.0.0  
> **适用产线**：日照钢铁 1#ESP 产线层冷段  
> **最后更新**：2026-09

---

## 1. 项目概述

### 1.1 业务背景

ESP（Endless Strip Production）产线层冷段共 48 个辊道（分 4 组：1ESP1、1ESP2、1ESP3 及转速组），通过实时采集每个辊道的电流与转速数据，识别跳闸、卡阻、电流缓慢升高等异常状态，避免因辊道故障导致带钢冷却不均、产品质量下降或非计划停机。

### 1.2 核心痛点

| 痛点 | 说明 |
|------|------|
| 人工巡检局限 | 无法实时发现辊道异常，响应滞后 |
| 固定阈值误报 | 停机/减速时电流降低被误判为跳闸 |
| 缓慢故障漏报 | 电流缓慢上升（如 4A→7A）无法被阈值规则检出 |
| 缺乏可视化 | 缺少直观的辊道状态总览和三维可视化手段 |

### 1.3 系统目标

1. **实时监控**：5 分钟周期采集全量辊道电流/转速，秒级展示
2. **智能检测**：多维度异常检测模型，覆盖跳闸、卡阻、趋势异常
3. **自适应预警**：基于辊道个体化基准值的自适应阈值，替代固定阈值
4. **报警管理**：报警记录持久化、确认/删除、状态筛选
5. **可视化看板**：二维统计看板 + 三维辊道状态可视化

---

## 2. 系统架构

```
┌──────────────────────────────────────────────────────────────────┐
│                          用户层                                   │
│  ┌──────────────┐   ┌──────────────┐   ┌──────────────────┐     │
│  │  Web 浏览器   │   │  3D 大屏展示  │   │ 移动端（预留）    │     │
│  └──────┬───────┘   └──────┬───────┘   └──────────────────┘     │
└─────────┼──────────────────┼────────────────────────────────────┘
          │                  │
          ▼                  ▼
┌──────────────────────────────────────────────────────────────────┐
│                       反向代理层 (Nginx)                          │
│  • 80 端口对外    • /api/ → 127.0.0.1:8080                       │
│  • 前端静态资源    • Gzip 压缩    • 静态资源 7 天缓存             │
└──────────────────────────┬───────────────────────────────────────┘
                           │
          ┌────────────────┼────────────────┐
          ▼                                  ▼
┌──────────────────────┐          ┌──────────────────────────┐
│     前端 (Vue 3)      │          │  后端 (Node.js/Express)   │
│  • 主控界面 Dashboard │          │  • /api/rollers           │
│  • 历史曲线 History   │          │  • /api/current           │
│  • 报警管理 Alarm     │          │  • /api/speed             │
│  • 三维可视化 (Three) │          │  • /api/alarms            │
│                       │          │  • /api/history           │
│                       │          │  • /api/stats/*           │
└──────────────────────┘          └────────────┬─────────────┘
                                               │
                    ┌──────────────────────────┼────────────────┐
                    ▼                          ▼                ▼
         ┌─────────────────┐    ┌───────────────────┐   ┌──────────┐
         │  外部实时数据API  │    │  外部历史采样API    │   │  MySQL   │
         │  (recentVal)     │    │  (samplingQuery)   │   │  报警库  │
         └─────────────────┘    └───────────────────┘   └──────────┘

┌──────────────────────────────────────────────────────────────────┐
│                    离线检测引擎 (Python)                          │
│  comprehensive_detection_v5.py                                   │
│  • 每 5 分钟从 API 拉取电流/转速数据                              │
│  • 执行多阶段异常检测流水线                                       │
│  • 将报警结果写入 MySQL roller_alerts 表                          │
└──────────────────────────────────────────────────────────────────┘
```

---

## 3. 技术栈

### 3.1 前端

| 技术 | 版本 | 用途 |
|------|------|------|
| Vue 3 | 3.4.x | 前端框架（Composition API + `<script setup>`） |
| TypeScript | 5.4.x | 类型系统 |
| Vite | 5.2.x | 构建工具 |
| Element Plus | 2.7.x | UI 组件库（约束：不引入新 UI 依赖） |
| Vue Router | 4.3.x | 路由管理（History 模式） |
| Pinia | 2.1.x | 状态管理 |
| ECharts | 5.5.x | 数据可视化图表 |
| Three.js | — | 三维辊道模型渲染 |
| Axios | 1.7.x | HTTP 请求（baseURL: `/api`，timeout: 15s） |

### 3.2 后端（生产环境，Node.js）

| 技术 | 版本 | 用途 |
|------|------|------|
| Node.js | 18+ | 运行时 |
| Express | 5.2.x | Web 框架 |
| mysql2 | — | MySQL 连接池（Promise API） |
| node-fetch (native) | — | 外部 API 调用 |

### 3.3 后端（备用，Java Spring Boot）

| 技术 | 版本 | 用途 |
|------|------|------|
| Java | 1.8 | 后端语言 |
| Spring Boot | 2.7.18 | 后端框架 |
| Maven | — | 构建工具 |

### 3.4 异常检测引擎

| 技术 | 版本 | 用途 |
|------|------|------|
| Python | 3.x (Conda) | 检测脚本运行环境 |
| NumPy / Pandas | — | 数据处理 |
| scikit-learn | — | IsolationForest、KMeans |
| SciPy | — | 统计分析 |
| PyTorch (可选) | — | 自编码器神经网络 |
| pymysql | — | 数据库写入 |
| requests | — | API 数据拉取 |

### 3.5 基础设施

| 组件 | 说明 |
|------|------|
| Nginx | 反向代理，80 端口对外，代理 /api/ 到 8080 |
| MySQL 8.x | 报警数据持久化（`laminar_rt_db.roller_alerts`） |
| systemd | 后端服务进程管理 |
| Rocky Linux | 生产服务器操作系统 |

---

## 4. 项目结构

```
d:\程序开发\层冷辊道软件自立项目\
│
├── frontend/                        # 前端应用
│   ├── src/
│   │   ├── api/                     # API 接口封装
│   │   │   └── dashboard.ts
│   │   ├── components/              # 公共组件
│   │   │   ├── Layout.vue           # 主布局（侧边栏 + 头部 + 内容区）
│   │   │   └── Roller3D.vue         # 三维辊道可视化组件
│   │   ├── router/
│   │   │   └── index.ts             # 路由配置
│   │   ├── stores/                  # Pinia 状态管理
│   │   ├── utils/
│   │   │   └── request.ts           # Axios 实例封装
│   │   ├── views/
│   │   │   ├── Dashboard.vue        # 主控界面（统计卡片 + 3D + 柱状图）
│   │   │   ├── HistoryChart.vue     # 历史电流曲线
│   │   │   └── Alarm.vue            # 报警管理
│   │   ├── App.vue
│   │   └── main.ts
│   ├── .env.development             # 开发环境变量
│   ├── .env.production              # 生产环境变量
│   ├── vite.config.ts
│   ├── package.json
│   ├── SPEC.md                      # 前端规格说明
│   └── API_SPEC.md                  # API 接口文档
│
├── backend/                         # Java Spring Boot 后端（备用）
│   ├── src/main/java/com/rizhao/esp/
│   │   ├── EspApplication.java
│   │   ├── config/
│   │   ├── controller/
│   │   ├── entity/
│   │   ├── service/
│   │   └── utils/
│   └── pom.xml
│
├── deploy/                          # 部署配置与脚本
│   ├── backend/
│   │   └── server.mjs               # Node.js 后端（当前生产运行）
│   ├── frontend/                    # 前端构建产物（部署副本）
│   ├── scripts/
│   │   ├── deploy.sh                # Rocky Linux 一键部署
│   │   ├── backup.sh                # 备份脚本
│   │   ├── rollback.sh              # 回滚脚本
│   │   └── update.sh                # 更新脚本
│   ├── offline/                     # 离线部署包方案
│   ├── esp-nginx.conf               # Nginx 配置
│   ├── esp-backend.service           # systemd 服务单元
│   ├── application-prod.properties   # Java 后端生产配置
│   └── DEPLOY.md                    # 部署文档
│
├── comprehensive_detection_v5.py    # 异常检测引擎（最新版 v5）
├── comprehensive_detection_v3.py    # 异常检测引擎（v3 稳定版）
├── meter_ledger.csv                 # 辊道台账（点位配置）
├── roller_baselines.json            # 辊道个体化基准值持久化
├── build-deploy.bat                 # Windows 打包脚本
├── build-deploy.sh                  # Linux 打包脚本
└── 项目汇报_模型优化历程.md           # 项目汇报材料
```

## 任务边界与模块职责

### 前端 (frontend/)

**职责范围**：用户界面展示、交互逻辑、数据可视化
**不包含**：业务计算逻辑、数据持久化、异常检测算法
**变更影响**：修改 views/ 或 components/ 仅影响前端展示；修改 router/ 可能影响页面导航
**接口依赖**：通过 Axios 调用 `/api/*` 接口，与后端为契约式依赖

### 后端 (deploy/backend/)

**职责范围**：RESTful API 服务、数据代理转发、MySQL 读写、外部 API 缓存
**不包含**：前端渲染逻辑、异常检测算法、定时任务调度
**变更影响**：修改 server.mjs 可能影响所有前端页面；修改 API 路由需同步更新前端 api/ 和 API_SPEC.md
**运行环境**：Node.js 18+，生产环境通过 systemd 管理

### 异常检测引擎 (comprehensive_detection_v5.py)

**职责范围**：定时从外部 API 拉取数据、执行多阶段异常检测、生成报警记录写入 MySQL
**不包含**：前端界面、API 服务、数据查询接口
**变更影响**：修改检测逻辑可能影响报警准确率；修改数据库写入格式需同步更新后端查询逻辑
**运行环境**：Python 3.x (Conda)，每 5 分钟通过 cron/systemd 定时器执行

### 数据文件

| 文件 | 职责 | 变更注意 |
|------|------|---------|
| `meter_ledger.csv` | 辊道台账（点位配置） | 修改后需重启后端服务生效 |
| `roller_baselines.json` | 个体化基准值持久化 | 由检测引擎自动维护，手动修改需谨慎 |

### 变更边界原则

1. **前端变更**：只修改 `frontend/src/` 内文件，不触碰后端或检测引擎
2. **后端变更**：修改 `deploy/backend/server.mjs` 时，需同步更新 `frontend/API_SPEC.md`
3. **检测引擎变更**：只修改 `comprehensive_detection_v5.py`，不修改前端或后端
4. **部署变更**：修改 `deploy/` 内脚本时，需验证生产环境兼容性
5. **数据变更**：修改 `meter_ledger.csv` 后，必须重启后端服务

---

## 5. 功能模块

### 5.1 主控界面（Dashboard）

**路由**：`/dashboard`（默认首页）

| 功能 | 说明 |
|------|------|
| 设备统计卡片 | 显示辊道组数、总数、故障/正常数量 |
| 报警统计卡片 | 显示总报警数、待处理/已处理数，按类型（跳闸/严重跳闸/卡阻）分类 |
| 更换统计卡片 | 显示月度更换量 |
| 三维辊道可视化 | Three.js 渲染层冷段辊道 3D 模型，鼠标悬停显示状态 |
| 分组柱状图 | ECharts 按工段分组展示各辊道实时电流 |

**数据刷新**：30 秒自动轮询

### 5.2 历史曲线（HistoryChart）

**路由**：`/history`

| 功能 | 说明 |
|------|------|
| 辊道选择 | 选择指定辊道查看电流历史 |
| 时间范围 | 默认最近 30 分钟，支持自定义时间范围 |
| 曲线展示 | ECharts 折线图，支持缩放、数据点悬浮提示 |
| 批量查询 | 支持同时查看多个辊道历史曲线 |

**数据来源**：外部历史采样 API（`samplingQuery`），采样间隔 60 秒

### 5.3 报警管理（Alarm）

**路由**：`/alarm`

| 功能 | 说明 |
|------|------|
| 报警列表 | 展示所有报警记录（持续时间 ≥ 3 秒） |
| 状态筛选 | 按未确认（unconfirmed）/ 已确认（confirmed）筛选 |
| 确认操作 | 单条确认 / 全部确认 |
| 删除操作 | 单条删除 / 清空已确认 |
| 报警字段 | 辊道名称、报警类型、报警时间、起止时间、持续时长、描述、状态 |

**数据来源**：MySQL `laminar_rt_db.roller_alerts` 表

### 5.4 异常检测引擎（Python）

**脚本**：`comprehensive_detection_v5.py`（最新版本）

**运行方式**：每 5 分钟定时执行（`interval_seconds: 300`），每次分析最近 5 分钟数据窗口

#### 5.4.1 检测流水线

```
数据采集（API）
    ↓
IQR 粗筛（四分位距过滤离群点）
    ↓
残差检测 + 波动率检测（移动窗口，向量化）
    ↓
0 值检测 / 高值检测（分级报警）
    ↓
孤立森林复核（机器学习二次验证）
    ↓
自编码器补充检测（PyTorch 神经网络，可选）
    ↓
时间上下文约束（前后 K 个采样点验证）
    ↓
状态聚类（KMeans 分组）
    ↓
共性问题分析（整组同时报警 → 合并为共性问题）
    ↓
自适应基准值预警（个体化 EMA + σ）
    ↓
去重过滤（5 分钟窗口去重）
    ↓
数据库写入（MySQL roller_alerts）
```

#### 5.4.2 报警类型

| 报警类型 | 触发条件 | 说明 |
|---------|---------|------|
| **跳闸报警** | 组内平均电流 > 3.0A 且自身电流 < 0.7A 持续 ≥ 3s | 辊子停止转动 |
| **严重跳闸报警** | 满足跳闸条件且持续 ≥ 600s | 长时间电流中断 |
| **卡阻报警** | 电流 > 组内均值 × 1.30 且差值 > 5.0A 持续 ≥ 3s | 辊子机械卡阻 |
| **趋势报警** | 基准偏差 > k×σ 且线性回归斜率 > 0.002A/s 持续 ≥ 60s | 电流缓慢升高预警 |

#### 5.4.3 自适应基准值机制（v5 核心）

- **稳态识别**：转速 > 30rpm、电流 ∈ [2.0, 8.0]A、局部斜率 < 0.01A/s
- **基准计算**：稳态段电流中位数作为个体基准值
- **EMA 融合**：历史基准与新基准通过指数移动平均融合（α=0.7）
- **持久化**：基准值保存至 `roller_baselines.json`，重启后可恢复
- **预警触发**：`current > baseline + k × σ`（k=3.0），兜底 k=2.0

#### 5.4.4 停机过滤

- 引入转速数据辅助判断，转速 < 0.5 时判定为停机状态
- 停机状态下跳过卡阻检测，避免误报

## 需求追踪矩阵

| 功能需求 | 实现文件 | 所属模块 | 说明 |
|---------|---------|---------|------|
| 实时电流监控 | `frontend/src/views/Dashboard.vue` | 前端 | 主控界面展示 |
| | `deploy/backend/server.mjs` | 后端 | `/api/current` 接口 |
| 历史曲线查询 | `frontend/src/views/HistoryChart.vue` | 前端 | 历史数据页面 |
| | `deploy/backend/server.mjs` | 后端 | `/api/history` 接口 |
| 报警管理 | `frontend/src/views/Alarm.vue` | 前端 | 报警列表页面 |
| | `deploy/backend/server.mjs` | 后端 | `/api/alarms` 接口 |
| 三维辊道可视化 | `frontend/src/components/Roller3D.vue` | 前端 | Three.js 3D 渲染 |
| 设备统计 | `frontend/src/views/Dashboard.vue` | 前端 | 统计卡片展示 |
| | `deploy/backend/server.mjs` | 后端 | `/api/stats/*` 接口 |
| 异常检测 | `comprehensive_detection_v5.py` | 检测引擎 | 多阶段检测流水线 |
| 自适应预警 | `comprehensive_detection_v5.py` | 检测引擎 | EMA + σ 自适应基准 |
| | `roller_baselines.json` | 数据 | 基准值持久化 |
| 报警持久化 | `deploy/backend/server.mjs` | 后端 | MySQL 读写 |
| | `comprehensive_detection_v5.py` | 检测引擎 | 报警写入 |
| 外部数据采集 | `comprehensive_detection_v5.py` | 检测引擎 | recentVal/samplingQuery API |
| | `deploy/backend/server.mjs` | 后端 | 实时数据缓存 |
| 辊道台账管理 | `meter_ledger.csv` | 数据 | 点位配置 |
| | `deploy/backend/server.mjs` | 后端 | 辊道信息读取 |

---

## 6. 数据源

### 6.1 辊道台账

**文件**：`meter_ledger.csv`

| 字段 | 说明 |
|------|------|
| id | 辊道序号 |
| instance_name | 实例名称（如 LcRt1） |
| attr_id | 数据点位 ID |
| GDMC | 工段分组（1ESP1 / 1ESP2 / 1ESP3 / ZS） |

> ZS 组为转速组，前端和统计中均被过滤

### 6.2 实时电流 API

- **地址**：`https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exRedisManage/recentVal/single`
- **方法**：POST
- **参数**：`{ attrId: <点位ID> }`
- **返回**：`{ code: "0", data: { time, value } }`
- **缓存**：30 秒 TTL，避免频繁请求

### 6.3 历史采样 API

- **地址**：`https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/samplingQuery`
- **方法**：POST
- **参数**：`{ attrIds: [], startTime, endTime, samplingNum: "60000" }`
- **返回上限**：60000 采样点

### 6.4 数据库

| 配置项 | 值 |
|--------|-----|
| Host | 10.51.190.70:3306 |
| Database | laminar_rt_db |
| 核心表 | roller_alerts |

**roller_alerts 表结构**：

| 字段 | 类型 | 说明 |
|------|------|------|
| id | INT (PK) | 自增主键 |
| instance_name | VARCHAR | 辊道实例名 |
| alert_type | VARCHAR | 报警类型（跳闸报警/严重跳闸报警/卡阻报警） |
| alert_time | DATETIME | 报警时间 |
| start_time | DATETIME | 异常开始时间 |
| end_time | DATETIME | 异常结束时间 |
| duration | INT | 持续秒数 |
| description | TEXT | 报警描述 |
| status | VARCHAR | 状态（unconfirmed / confirmed） |

---

## 7. API 接口

### 7.1 统一响应格式

```json
{
  "code": 0,
  "message": "success",
  "data": { ... }
}
```

| code | 含义 |
|------|------|
| 0 | 成功 |
| 400 | 参数错误 |
| 401 | 未授权 |
| 404 | 资源不存在 |
| 500 | 服务器错误 |

### 7.2 接口列表

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/rollers` | 获取所有辊道信息（按工段分组，排除 ZS） |
| GET | `/api/current` | 获取所有辊道实时电流数据 |
| GET | `/api/current/:group` | 获取指定工段的电流数据 |
| GET | `/api/speed` | 获取各工段转速数据 |
| GET | `/api/stats/equipment` | 设备统计（组数/辊道数/故障数） |
| GET | `/api/stats/alarm` | 报警统计（按类型分类：跳闸/严重跳闸/卡阻） |
| GET | `/api/stats/replace` | 更换统计 |
| GET | `/api/alarms?status=` | 获取报警记录（支持状态筛选） |
| POST | `/api/alarms/:id/acknowledge` | 确认单条报警 |
| POST | `/api/alarms/acknowledge-all` | 确认全部报警 |
| DELETE | `/api/alarms/:id` | 删除单条报警 |
| DELETE | `/api/alarms/clear-confirmed` | 清空已确认报警 |
| GET | `/api/history?attrId=&startTime=&endTime=` | 查询单点位历史数据 |
| POST | `/api/history/batch` | 批量查询多点位历史数据 |

---

## 8. 路由结构

| 路径 | 组件 | 说明 |
|------|------|------|
| `/` | — | 重定向到 `/dashboard` |
| `/dashboard` | Dashboard.vue | 主控界面（默认页） |
| `/history` | HistoryChart.vue | 历史电流曲线 |
| `/alarm` | Alarm.vue | 报警管理 |

> 参数监控（Monitor）和报表查询（Report）路由已预留但暂未启用

---

## 9. 部署架构

### 9.1 生产环境

| 项目 | 配置 |
|------|------|
| 操作系统 | Rocky Linux |
| Web 服务 | Nginx（80 端口） |
| 后端服务 | Node.js 18 / Express（8080 端口） |
| 进程管理 | systemd（`esp-layer-cooling-backend.service`） |
| 数据库 | MySQL 8.x（10.51.190.70:3306） |
| 检测引擎 | Python（Conda），定时任务每 5 分钟执行 |
| 部署目录 | `/opt/esp-layer-cooling/` |

### 9.2 部署目录结构

```
/opt/esp-layer-cooling/
├── backend/
│   └── server.mjs              # Node.js 后端服务
├── frontend/
│   └── dist/                   # 前端构建产物
├── data/
│   └── meter_ledger.csv        # 辊道台账
└── logs/                       # 日志目录
```

### 9.3 构建与发布流程

```
本地开发 (Windows)
    │
    ├── 前端构建：cd frontend && npm run build
    ├── 后端打包：cd backend && mvn clean package -DskipTests
    ├── 打包发布：build-deploy.bat
    │
    ▼
上传至服务器 (scp)
    │
    ▼
服务器部署
    ├── ./deploy/scripts/deploy.sh <服务器IP>
    │   ├── 安装 JDK 8 / Nginx
    │   ├── 创建目录结构
    │   ├── 复制 JAR / 前端文件 / CSV
    │   ├── 配置 systemd / Nginx
    │   ├── 开放防火墙端口
    │   └── 启动服务
    │
    ▼
访问 http://<服务器IP>/
```

### 9.4 服务管理命令

```bash
# 后端服务
systemctl status esp-layer-cooling-backend
systemctl restart esp-layer-cooling-backend
systemctl stop esp-layer-cooling-backend
journalctl -u esp-layer-cooling-backend -f

# Nginx
systemctl reload nginx
nginx -t

# 检测引擎（手动）
cd /opt/esp-layer-cooling && conda activate <env> && python comprehensive_detection_v5.py
```

---

## 10. 开发规范

### 10.1 前端规范

| 规范 | 要求 |
|------|------|
| 代码风格 | 2 空格缩进，单引号，不使用分号，最大行宽 120 |
| 组件 API | 组合式 API（`<script setup lang="ts">`） |
| 命名 | 组件 PascalCase，工具 camelCase，常量 UPPER_SNAKE_CASE |
| UI 约束 | 仅使用 Element Plus 组件，不引入新 UI 依赖 |
| 图表 | 使用 ECharts 5.x |
| 路由跳转 | `router.push()` + query 参数传递筛选条件 |
| 代码检查 | ESLint + Prettier，生产环境禁止 `console` 和 `debugger` |

### 10.2 后端规范

| 规范 | 要求 |
|------|------|
| 响应格式 | 统一 `{ code, message, data }` 结构 |
| 数据过滤 | ZS 组数据在前端和后端均需过滤 |
| 缓存策略 | 外部 API 数据缓存 30 秒 TTL |
| 数据库连接 | 连接池模式，connectionLimit=10 |
| 报警筛选 | 仅返回 `duration >= 3` 的报警记录 |

### 10.3 检测引擎规范

| 规范 | 要求 |
|------|------|
| 检测周期 | 300 秒（5 分钟） |
| 数据窗口 | 5 分钟 |
| 去重窗口 | 5 分钟 |
| 日志 | 同时输出到文件和控制台 |
| 异常处理 | API 请求失败时重试，降级使用缓存数据 |

---

## 11. 模型演进历程

| 版本 | 时间 | 核心特性 |
|------|------|---------|
| V1 | 2026.05 前 | 固定阈值规则（<0.2A 跳闸，>9.0A 高值），误报率 35% |
| V2 | 2026.05~06 | 多维度统计（IQR + 残差 + 波动率 + 孤立森林 + 自编码器），误报率降 40% |
| V3 | 2026.07~ | 组内相对阈值 + 转速辅助 + 趋势检测 + 共性问题合并，准确率 88%~92% |
| V5 | 当前 | 自适应个体基准值（EMA + σ）+ 持久化 + 状态聚类，全面自适应 |

---

## 12. 关键配置参数

### 12.1 检测引擎阈值（comprehensive_detection_v5.py CONFIG）

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `iqr_factor` | 3.0 | IQR 异常倍率 |
| `zero_threshold` | 1.0A | 零电流判定阈值 |
| `zero_min_duration` | 3s | 跳闸最小持续时间 |
| `zero_severe_duration` | 600s | 严重跳闸持续时间 |
| `trip_group_avg_threshold` | 3.0A | 跳闸判定-组均电流下限 |
| `trip_self_threshold` | 0.7A | 跳闸判定-自身电流上限 |
| `block_relative_threshold` | 1.30 | 卡阻-相对组均倍率 |
| `block_diff_threshold` | 5.0A | 卡阻-绝对差值 |
| `trend_threshold_slope` | 0.002 A/s | 趋势报警斜率阈值 |
| `trend_threshold_diff` | 0.5A | 趋势报警变化量阈值 |
| `trend_min_duration` | 60s | 趋势报警最小持续时间 |
| `warning_sigma_multiplier` | 3.0 | 自适应预警 k 倍 σ |
| `baseline_ema_alpha_base` | 0.7 | 基准值 EMA 历史权重 |
| `interval_seconds` | 300 | 检测周期（秒） |
| `window_minutes` | 5 | 数据窗口（分钟） |

### 12.2 后端配置

| 参数 | 值 | 说明 |
|------|-----|------|
| 服务端口 | 8080 | 后端监听端口 |
| 缓存 TTL | 30s | 外部 API 数据缓存时间 |
| 批量并发 | 10 | 外部 API 每批并发请求数 |
| 连接池 | 10 | MySQL 最大连接数 |
| 历史采样 | 60000 | 历史 API 最大采样点数 |

---

## 13. 未来规划

| 优先级 | 方向 | 说明 |
|--------|------|------|
| 高 | 大模型月度分析 | 引入大模型自动生成辊道月度运行报告 |
| 高 | 实时报警推送 | 微信/短信/钉钉通知 |
| 中 | 历史数据批量回溯 | 支持任意时间段全量检测 |
| 中 | 模型参数自动调优 | 基于历史数据自动优化阈值参数 |
| 低 | 多产线扩展 | 支持其他 ESP 产线接入 |

---

## 附录 A：辊道分组

| 工段 | 辊道数量 | 说明 |
|------|---------|------|
| 1ESP1 | ~35 | 第 1 段层冷辊道 |
| 1ESP2 | ~35 | 第 2 段层冷辊道 |
| 1ESP3 | ~35 | 第 3 段层冷辊道 |
| ZS | — | 转速组（前端/统计中过滤） |

> 共计约 145 个点位（含转速点位），详见 `meter_ledger.csv`

## 附录 B：相关文件索引

| 文件 | 说明 |
|------|------|
| `frontend/SPEC.md` | 前端技术规格 |
| `frontend/API_SPEC.md` | API 接口文档 |
| `deploy/DEPLOY.md` | 部署文档 |
| `deploy/offline/OFFLINE_DEPLOY.md` | 离线部署文档 |
| `项目汇报_模型优化历程.md` | 模型优化汇报 |
| `comprehensive_detection_v5.py` | 检测引擎（最新） |
| `comprehensive_detection_v3.py` | 检测引擎（稳定版） |
