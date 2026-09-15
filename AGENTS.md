# AGENTS.md — ESP 层冷辊道智能监控系统

> AI 助手项目指引文件。包含编码规范、架构约定和开发约束。

---

## 1. 项目概述

**ESP 层冷辊道智能监控系统**是日照钢铁 1#ESP 产线层冷段的实时监控平台，覆盖 48 个辊道的电流/转速数据采集、异常检测、报警管理和可视化展示。

- **业务目标**：实时发现辊道跳闸、卡阻、电流缓慢升高等异常，避免带钢冷却不均或非计划停机
- **检测周期**：每 5 分钟执行一次全量异常检测
- **核心创新**：个体化自适应基准值预警（EMA + σ），替代传统固定阈值

---

## 2. 技术栈与架构

### 2.1 全栈技术栈

| 层级 | 技术 | 版本 | 说明 |
|------|------|------|------|
| 前端 | Vue 3 + TypeScript + Vite | 3.4.x / 5.4.x / 5.2.x | Composition API + `<script setup>` |
| UI 库 | Element Plus | 2.7.x | 唯一 UI 依赖，禁止引入其他 UI 库 |
| 图表 | ECharts | 5.5.x | 数据可视化 |
| 3D 渲染 | Three.js | — | 辊道三维可视化 |
| 后端（生产） | Node.js + Express | 18+ / 5.2.x | 8080 端口 |
| 后端（备用） | Java + Spring Boot | 8 / 2.7.18 | Maven 构建 |
| 检测引擎 | Python | 3.x (Conda) | `comprehensive_detection_v5.py` |
| 数据库 | MySQL | 8.x | `laminar_rt_db.roller_alerts` |
| 反向代理 | Nginx | — | 80 端口 |
| 进程管理 | systemd | — | `esp-layer-cooling-backend.service` |

### 2.2 部署架构

```
用户层 (浏览器/3D大屏)
    ↓
Nginx (80端口) → /api/ → Node.js (8080)
    ↓
前端静态资源 (frontend/dist/)
    ↓
Python 检测引擎 (每5分钟定时)
    ↓
外部实时 API + MySQL 持久化
```

---

## 3. 项目结构

```
d:\程序开发\层冷辊道软件自立项目\
├── frontend/                          # Vue 3 前端应用
│   ├── src/
│   │   ├── api/                       # API 接口封装 (Axios)
│   │   ├── components/                # 公共组件 (Layout.vue, Roller3D.vue)
│   │   ├── router/                    # 路由配置 (index.ts)
│   │   ├── stores/                    # Pinia 状态管理
│   │   ├── utils/                     # 工具函数 (request.ts)
│   │   ├── views/                     # 页面视图
│   │   │   ├── Dashboard.vue          # 主控界面 (默认页)
│   │   │   ├── HistoryChart.vue       # 历史电流曲线
│   │   │   └── Alarm.vue              # 报警管理
│   │   ├── App.vue
│   │   └── main.ts
│   ├── .env.development / .env.production
│   ├── SPEC.md                        # 前端技术规格
│   └── API_SPEC.md                    # API 接口文档
│
├── backend/                           # Java Spring Boot (备用)
│   └── src/main/java/com/rizhao/esp/
│
├── deploy/                            # 部署配置与脚本
│   ├── backend/server.mjs              # Node.js 后端服务 (当前生产)
│   ├── scripts/                       # deploy.sh, backup.sh, rollback.sh, update.sh
│   ├── esp-nginx.conf                # Nginx 配置
│   ├── esp-backend.service           # systemd 服务单元
│   └── DEPLOY.md                      # 部署文档
│
├── comprehensive_detection_v5.py      # 异常检测引擎 (最新版)
├── comprehensive_detection_v3.py      # 异常检测引擎 (稳定版)
├── meter_ledger.csv                   # 辊道台账 (点位配置)
├── roller_baselines.json              # 个体化基准值持久化
├── SPEC.md                            # 项目整体技术规格
└── AGENTS.md                          # 本文件
```

---

## 4. 编码规范

### 4.1 通用规范

| 规范 | 要求 |
|------|------|
| 缩进 | 2 空格 |
| 引号 | 单引号 |
| 分号 | 不使用 |
| 最大行宽 | 120 字符 |
| 组件命名 | PascalCase (如 `Dashboard.vue`) |
| 工具函数 | camelCase (如 `request.ts`) |
| 常量 | UPPER_SNAKE_CASE |
| 类型/接口 | PascalCase 前缀加描述 (如 `EquipmentStats`) |

### 4.2 前端规范 (Vue 3 + TypeScript)

- 使用 **Composition API** + `<script setup lang="ts">`
- Props 必须类型定义，事件使用 `emit` 声明
- UI 约束：**仅使用 Element Plus，禁止引入新 UI 依赖**
- HTTP 请求：Axios，baseURL `/api`，timeout 15s
- 图表：ECharts 5.x
- 路由：Vue Router 4.x，History 模式
- 状态管理：Pinia 2.x

### 4.3 后端规范 (Node.js / Java)

- **统一响应格式**：`{ code, message, data }`
  - `code: 0` = 成功
  - `code: 400` = 参数错误
  - `code: 401` = 未授权
  - `code: 404` = 资源不存在
  - `code: 500` = 服务器错误
- **数据过滤**：ZS 组数据在前端和后端均需过滤
- **缓存策略**：外部 API 数据缓存 30 秒 TTL
- **数据库连接**：连接池模式，connectionLimit=10
- **报警筛选**：仅返回 `duration >= 3` 的报警记录

### 4.4 Python 检测引擎规范

- **检测周期**：300 秒（5 分钟）
- **数据窗口**：5 分钟
- **去重窗口**：5 分钟
- **日志**：同时输出到文件和控制台
- **异常处理**：API 请求失败时重试，降级使用缓存数据

---

## 5. 路由结构

| 路径 | 组件 | 说明 |
|------|------|------|
| `/` | — | 重定向到 `/dashboard` |
| `/dashboard` | `Dashboard.vue` | 主控界面（默认首页） |
| `/history` | `HistoryChart.vue` | 历史电流曲线 |
| `/alarm` | `Alarm.vue` | 报警管理 |

> 参数监控 (`/monitor`) 和报表查询 (`/report`) 路由已预留但暂未启用。

---

## 6. 核心 API 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/rollers` | 获取所有辊道信息（按工段分组，排除 ZS） |
| GET | `/api/current` | 获取所有辊道实时电流数据 |
| GET | `/api/current/:group` | 获取指定工段的电流数据 |
| GET | `/api/speed` | 获取各工段转速数据 |
| GET | `/api/stats/equipment` | 设备统计（组数/辊道数/故障数） |
| GET | `/api/stats/alarm` | 报警统计（按类型分类） |
| GET | `/api/stats/replace` | 更换统计 |
| GET | `/api/alarms?status=` | 获取报警记录（支持状态筛选） |
| POST | `/api/alarms/:id/acknowledge` | 确认单条报警 |
| POST | `/api/alarms/acknowledge-all` | 确认全部报警 |
| DELETE | `/api/alarms/:id` | 删除单条报警 |
| DELETE | `/api/alarms/clear-confirmed` | 清空已确认报警 |
| GET | `/api/history?attrId=&startTime=&endTime=` | 查询单点位历史数据 |
| POST | `/api/history/batch` | 批量查询多点位历史数据 |

完整 API 文档见 [frontend/API_SPEC.md](frontend/API_SPEC.md)。

---

## 7. 异常检测引擎核心逻辑

### 7.1 检测流水线

```
数据采集 (API)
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

### 7.2 报警类型

| 报警类型 | 触发条件 | 说明 |
|---------|---------|------|
| **跳闸报警** | 组内平均电流 > 3.0A 且自身电流 < 0.7A 持续 ≥ 3s | 辊子停止转动 |
| **严重跳闸报警** | 满足跳闸条件且持续 ≥ 600s | 长时间电流中断 |
| **卡阻报警** | 电流 > 组内均值 × 1.30 且差值 > 5.0A 持续 ≥ 3s | 辊子机械卡阻 |
| **趋势报警** | 基准偏差 > k×σ 且线性回归斜率 > 0.002A/s 持续 ≥ 60s | 电流缓慢升高预警 |

### 7.3 自适应基准值机制 (v5 核心)

- **稳态识别**：转速 > 30rpm、电流 ∈ [2.0, 8.0]A、局部斜率 < 0.01A/s
- **基准计算**：稳态段电流中位数作为个体基准值
- **EMA 融合**：历史基准与新基准通过指数移动平均融合（α=0.7）
- **持久化**：基准值保存至 `roller_baselines.json`，重启后可恢复
- **预警触发**：`current > baseline + k × σ`（k=3.0），兜底 k=2.0

---

## 8. 开发约束

### 8.1 前端约束

1. **UI 依赖**：仅使用 Element Plus，禁止引入新 UI 依赖
2. **代码检查**：ESLint + Prettier，生产环境禁止 `console` 和 `debugger`
3. **路由跳转**：`router.push()` + query 参数传递筛选条件
4. **数据刷新**：Dashboard 30 秒自动轮询
5. **ZS 组过滤**：前端和后端均需过滤 ZS 组数据

### 8.2 后端约束

1. **响应格式**：严格使用 `{ code, message, data }` 结构
2. **缓存**：外部 API 数据缓存 30 秒 TTL
3. **连接池**：MySQL 最大连接数 10
4. **报警筛选**：仅返回 `duration >= 3` 的报警记录
5. **并发控制**：外部 API 每批并发请求数 10

### 8.3 检测引擎约束

1. **检测周期**：固定 300 秒（5 分钟）
2. **数据窗口**：固定 5 分钟
3. **去重窗口**：固定 5 分钟
4. **停机过滤**：转速 < 0.5 时判定为停机状态，跳过卡阻检测
5. **日志输出**：同时输出到文件和控制台
6. **异常降级**：API 请求失败时重试，降级使用缓存数据

---

## 9. 相关文档索引

| 文件 | 说明 |
|------|------|
| `SPEC.md` | 项目整体技术规格说明 |
| `frontend/SPEC.md` | 前端技术规格说明 |
| `frontend/API_SPEC.md` | API 接口文档 |
| `deploy/DEPLOY.md` | 部署指南 |
| `deploy/offline/OFFLINE_DEPLOY.md` | 离线部署文档 |
| `项目汇报_模型优化历程.md` | 模型优化汇报材料 |
| `comprehensive_detection_v5.py` | 检测引擎（最新版） |
| `comprehensive_detection_v3.py` | 检测引擎（稳定版） |

---

## 10. 变更记录

| 日期 | 版本 | 说明 |
|------|------|------|
| 2026-09 | 1.0.0 | 初始版本，基于 `SPEC.md` 和 `frontend/SPEC.md` 整理 |
