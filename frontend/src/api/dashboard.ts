import request from '@/utils/request'

// ==================== 类型定义 ====================

/** 设备统计 */
export interface EquipmentStats {
  totalGroups: number
  faultGroups: number
  normalGroups: number
  totalRollers: number
  faultRollers: number
  normalRollers: number
}

/** 报警统计 */
export interface AlarmStats {
  total: number
  pending: number
  processed: number
  ignored: number
  byType?: {
    '跳闸报警': { pending: number; processed: number }
    '严重跳闸报警': { pending: number; processed: number }
    '卡阻报警': { pending: number; processed: number }
  }
}

/** 更换统计 */
export interface ReplaceStats {
  monthlyReplace: number
  replaceRollers: number
  channelReplaced: number
  channelSuggest: number
  channelRate: number
  motorReplaced: number
  motorSuggest: number
  motorRate: number
}

/** 报警排行项 */
export interface AlarmRankItem {
  instance_name: string
  total_count: number
  trip_count: number
  block_count: number
  warn_count: number
}

/** 辊道电流数据 */
export interface RollerCurrent {
  id: number
  instance_name: string
  attr_id: number
  current: number
  group: string
  timestamp: string
}

/** 转速数据 */
export interface SpeedData {
  group: string
  instance_name: string
  attr_id: number
  speed: number
}

/** 辊道项（前端展示用） */
export interface RollerItem {
  id: number
  current: number
}

/** 辊道组（前端展示用） */
export interface RollerGroup {
  name: string
  rollers: RollerItem[]
}

/** 通用响应格式 */
export interface ApiResponse<T> {
  code: number
  message: string
  data: T
}

// ==================== API 接口 ====================

/** 产线标识：1#ESP（1ESP*，已接入电流）/ 2#~5#ESP（EHM 占位）/ 2150（2150G*，电机电流按辊道求和） */
export type LineType = '1#ESP' | '2#ESP' | '3#ESP' | '4#ESP' | '5#ESP' | '2150'

/**
 * 获取设备统计
 * @param line 产线筛选（可选，不传返回全部）
 * @returns 设备统计数据
 */
export function getEquipmentStats(line?: LineType): Promise<ApiResponse<EquipmentStats>> {
  return request.get('/stats/equipment', { params: line ? { line } : {} })
}

/**
 * 获取报警统计
 * @param period 时间范围: 'day' | 'week' | 'month'
 */
export function getAlarmStats(period: string = 'month', line?: string): Promise<ApiResponse<AlarmStats>> {
  return request.get('/stats/alarm', { params: { period, line } })
}

/**
 * 获取更换统计
 * @param line EHM 产线名（如 1#ESP、2150），不传返回全部
 * @returns 更换统计数据
 */
export function getReplaceStats(line?: string): Promise<ApiResponse<ReplaceStats>> {
  return request.get('/stats/replace', { params: line ? { line } : {} })
}

/**
 * 获取报警排行前五
 * @param period 时间范围: 'day' | 'week' | 'month'
 */
export function getAlarmRank(period: string = 'day', line?: string): Promise<ApiResponse<AlarmRankItem[]>> {
  return request.get('/stats/alarm-rank', { params: { period, line } })
}

/**
 * 获取辊道电流数据
 * @param line 产线筛选（可选，不传返回全部）
 * @returns 所有辊道的电流数据
 */
export function getCurrentData(line?: LineType): Promise<ApiResponse<Record<string, RollerCurrent>>> {
  return request.get('/current', { params: line ? { line } : {} })
}

/**
 * 获取转速数据
 * @param line 产线筛选（可选，不传返回全部）
 * @returns 各组转速数据
 */
export function getSpeedData(line?: LineType): Promise<ApiResponse<Record<string, SpeedData>>> {
  return request.get('/speed', { params: line ? { line } : {} })
}

/** 历史数据点 */
export interface HistoryPoint {
  attrId: number
  currentValue: number
  recordTime: string
}

/**
 * 获取辊道信息（按组）
 * @param line 产线筛选（可选，不传返回全部）
 * @returns 按工段分组的辊道信息
 */
export function getRollersByGroup(line?: LineType): Promise<ApiResponse<Record<string, any[]>>> {
  return request.get('/rollers', { params: line ? { line } : {} })
}

/**
 * 获取指定点位的历史电流数据
 * @param attrId 点位 attr_id
 * @param startTime 开始时间（可选）
 * @param endTime 结束时间（可选）
 * @returns 历史数据点列表
 */
export function getRollerHistory(attrId: number, startTime?: string, endTime?: string): Promise<ApiResponse<HistoryPoint[]>> {
  const params: Record<string, any> = { attrId }
  if (startTime) params.startTime = startTime
  if (endTime) params.endTime = endTime
  return request.get('/history', { params, timeout: 120000 })
}

/**
 * 批量获取多个点位的历史电流数据
 * @param attrIds 点位 attr_id 数组
 * @param startTime 开始时间
 * @param endTime 结束时间
 * @returns 按 attrId 分组的历史数据
 */
export function getRollerHistoryBatch(attrIds: number[], startTime: string, endTime: string): Promise<ApiResponse<Record<string, HistoryPoint[]>>> {
  return request.post('/history/batch', { attrIds, startTime, endTime }, { timeout: 120000 })
}

/** 辊道+电机状态数据行 */
export interface RollerStatusRow {
  line?: string
  grp: string
  seq: number
  roll_code: string | null
  roll_upload: string | null
  roll_days: number | null
  roll_ratio: number | null
  roll_status: string | null
  roll_entity: string | null
  roll_creator: string | null
  roll_name: string | null
  roll_hist: number
  motor_code: string | null
  motor_upload: string | null
  motor_days: number | null
  motor_ratio: number | null
  motor_status: string | null
  motor_entity: string | null
  motor_creator: string | null
  motor_hist: number
  mileage: number | null
  alarm_count: number | null
  last_alarm: string | null
  // 来自 roller_status_map 映射表（DB 优先，EHM 兜底）
  map_id?: number | null
  instance_name?: string | null
  attr_id?: string | null
  map_description?: string | null
}

/** 编码映射行 */
export interface RollerStatusMapRow {
  id: number
  line: string
  grp: string
  seq: number
  instance_name: string | null
  attr_id: string | null
  roll_code: string | null
  motor_code: string | null
  description: string | null
  updated_at: string | null
}

/** 编码映射提交体 */
export interface RollerStatusMapPayload {
  line: string
  grp: string
  seq: number | string
  instance_name?: string
  attr_id?: string
  roll_code?: string
  motor_code?: string
  description?: string
}

/** 编码映射批量导入结果 */
export interface RollerStatusMapImportResult {
  mode: string
  inserted: number
  updated: number
  skipped: number
  failed: number
  errors: string[]
}

/** 辊道状态元信息 */
export interface RollerStatusMeta {
  updated_at: string
  build_ms: number
  scope: string
  lines?: string[]
  line_meta?: Record<string, { roll_total: number; motor_total: number; roll_cycle: number; roll_cycle_src: string; no_motor: string[] }>
  roll_total: number
  roll_raw: number
  roll_dup: number
  motor_total: number
  motor_raw: number
  motor_dup: number
  roll_cycle: number
  roll_cycle_src: string
  motor_cycle: number
  mileage_params?: { diameter_mm: number; effective_rpm: number; km_per_day: number }
  warn_ratio: number
  over_ratio: number
  no_motor: string[]
}

/** 辊道状态聚合接口返回 */
export interface RollerStatusOverview {
  meta: RollerStatusMeta
  cache: { cached: boolean; age_seconds: number; ttl: number; last_error: string | null }
  groups: { list: string[]; count: Record<string, number> }
  stats_all: { total: number; motor: Record<string, number>; roll: Record<string, number> }
  stats: { total: number; motor: Record<string, number>; roll: Record<string, number> }
  total: number
  rows: RollerStatusRow[]
}

/** 历史上下机记录 */
export interface RollerHistoryRecord {
  nodeCode: string | null
  nodeName: string | null
  nodePath: string | null
  matCode: string | null
  matNameSpec: string | null
  entityCode: string | null
  statusName: string | null
  isDownload: number | null
  uploadTime: string | null
  downloadTime: string | null
  onlineDuration: number | null
  actualReplaceCyc: number | null
  theoryReplaceCyc: number | null
  uploadCode: string | null
  downloadCode: string | null
  downloadReasonName: string | null
  downloadUserName: string | null
  creatorName: string | null
  orgName: string | null
  maintOrgName: string | null
}

/** 历史上下机查询结果 */
export interface RollerHistoryResult {
  node_code: string
  count: number
  records: RollerHistoryRecord[]
}

/**
 * 获取辊道+电机健康度聚合数据
 */
export function getRollerStatusOverview(params?: {
  group?: string; status?: string; kw?: string; sort?: string; order?: string; line?: string
}): Promise<ApiResponse<RollerStatusOverview>> {
  return request.get('/roller-status', { params })
}

// ==================== 辊道状态编码映射维护 ====================

/** 获取编码映射列表 */
export function getRollerStatusMap(line?: string): Promise<ApiResponse<RollerStatusMapRow[]>> {
  return request.get('/roller-status/map', { params: { line } })
}

/** 新增编码映射 */
export function createRollerStatusMap(data: RollerStatusMapPayload): Promise<ApiResponse<RollerStatusMapRow>> {
  return request.post('/roller-status/map', data)
}

/** 修改编码映射 */
export function updateRollerStatusMap(id: number, data: RollerStatusMapPayload): Promise<ApiResponse<RollerStatusMapRow>> {
  return request.put(`/roller-status/map/${id}`, data)
}

/** 删除编码映射 */
export function deleteRollerStatusMap(id: number): Promise<ApiResponse<{ id: number }>> {
  return request.delete(`/roller-status/map/${id}`)
}

/** 批量导入编码映射 */
export function importRollerStatusMap(rows: RollerStatusMapPayload[], mode: 'skip' | 'overwrite'): Promise<ApiResponse<RollerStatusMapImportResult>> {
  return request.post('/roller-status/map/bulk', { rows, mode }, { timeout: 60000 })
}

/**
 * 获取设备历史上下机记录
 * @param code nodeCode 或 entityCode
 * @param by 查询方式: 'node' 按位置, 'entity' 按实物
 */
export function getRollerStatusHistory(code: string, by: 'node' | 'entity' = 'entity'): Promise<ApiResponse<RollerHistoryResult>> {
  return request.get(`/roller-status/history/${encodeURIComponent(code)}`, { params: { by } })
}

// ==================== 设备台账维护 ====================

/** 台账行（设备名称 ↔ 点位ID 映射） */
export interface LedgerRow {
  id: number
  instance_name: string
  attr_id: string
  GDMC: string
  line: string
  desc: string
  updated_at: string | null
}

/** 台账提交体（新增/修改） */
export interface LedgerPayload {
  instance_name: string
  attr_id: string
  GDMC: string
  description?: string
}

/**
 * 查询台账列表
 * @param line 产线筛选：'2150' / 'ESP'，不传返回全部
 * @param kw 模糊关键字（名称/点位ID/工段/描述）
 */
export function getLedger(line?: string, kw?: string): Promise<ApiResponse<LedgerRow[]>> {
  return request.get('/ledger', { params: { line, kw } })
}

/** 新增台账行 */
export function createLedger(data: LedgerPayload): Promise<ApiResponse<{ id: number }>> {
  return request.post('/ledger', data)
}

/** 修改台账行 */
export function updateLedger(id: number, data: LedgerPayload): Promise<ApiResponse<{ id: number }>> {
  return request.put(`/ledger/${id}`, data)
}

/** 删除台账行 */
export function deleteLedger(id: number): Promise<ApiResponse<{ id: number }>> {
  return request.delete(`/ledger/${id}`)
}

/** 批量导入结果 */
export interface LedgerImportResult {
  mode: string
  inserted: number
  updated: number
  skipped: number
  failed: number
  errors: string[]
}

/** 批量导入台账（按设备名称判重：skip 跳过已存在 / overwrite 覆盖已存在） */
export function importLedger(rows: LedgerPayload[], mode: 'skip' | 'overwrite'): Promise<ApiResponse<LedgerImportResult>> {
  return request.post('/ledger/bulk', { rows, mode }, { timeout: 60000 })
}

// ==================== 高电流阈值配置 ====================

/** 阈值行 */
export interface ThresholdRow {
  id: number
  instance_name: string
  attr_id: string
  GDMC: string
  line: string
  high_threshold: number | null
}

/** 批量更新单项 */
export interface ThresholdBulkItem {
  id: number
  high_threshold: number
}

/** 获取阈值列表 */
export function getThresholds(line?: string): Promise<ApiResponse<ThresholdRow[]>> {
  return request.get('/thresholds', { params: { line } })
}

/** 修改单点位阈值 */
export function updateThreshold(id: number, highThreshold: number): Promise<ApiResponse<{ id: number; high_threshold: number }>> {
  return request.put(`/thresholds/${id}`, { high_threshold: highThreshold })
}

/** 批量更新阈值 */
export function updateThresholdsBulk(items: ThresholdBulkItem[]): Promise<ApiResponse<{ updated: number; failed: number; errors: string[] }>> {
  return request.put('/thresholds/bulk', { items }, { timeout: 30000 })
}

// ==================== 月度报告 ====================

/** 报告文件信息 */
export interface ReportFile {
  month: string
  filename: string
  mdFilename: string | null
  size: number
  hasDocx: boolean
  hasMd: boolean
  createdAt: string | null
}

/** 报告预览内容 */
export interface ReportPreview {
  content: string
  available: boolean
}

/** 获取月度报告列表 */
export function getReportList(): Promise<ApiResponse<ReportFile[]>> {
  return request.get('/reports')
}

/** 下载报告（DOCX） */
export function downloadReportUrl(filename: string): string {
  const base = import.meta.env.VITE_APP_API_URL || '/api'
  return `${base}/reports/${encodeURIComponent(filename)}/download`
}

/** 预览报告（返回 MD 内容） */
export function previewReport(filename: string): Promise<ApiResponse<ReportPreview>> {
  return request.get(`/reports/${encodeURIComponent(filename)}/preview`)
}

/** 手动触发报告生成 */
export function triggerReportGen(month?: string): Promise<ApiResponse<{ pid: number; month: string }>> {
  return request.post('/reports/generate', { month })
}
