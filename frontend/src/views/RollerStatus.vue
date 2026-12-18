<template>
  <div class="roller-status" v-loading="loading">
    <!-- 产线切换 -->
    <div class="line-switch-bar">
      <span class="line-switch-label">产线</span>
      <el-radio-group v-model="currentLine" size="default" @change="handleLineChange">
        <el-radio-button v-for="l in LINE_OPTIONS" :key="l" :value="l">{{ l }}</el-radio-button>
      </el-radio-group>
      <span v-if="currentLine === '2150'" class="line-tip">2150 电机台账尚未录入 EHM，电机列暂显示 —</span>
    </div>

    <!-- 顶部统计卡片 -->
    <el-row :gutter="16" class="stat-row">
      <el-col :span="6">
        <el-card shadow="hover" class="stat-card stat-motor">
          <div class="stat-label">电机超期</div>
          <div class="stat-value stat-over">{{ curStats.motor['超期'] || 0 }}</div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card shadow="hover" class="stat-card stat-motor">
          <div class="stat-label">电机预警</div>
          <div class="stat-value stat-warn">{{ curStats.motor['预警'] || 0 }}</div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card shadow="hover" class="stat-card stat-roll">
          <div class="stat-label">辊道超期</div>
          <div class="stat-value stat-over">{{ curStats.roll['超期'] || 0 }}</div>
        </el-card>
      </el-col>
      <el-col :span="6">
        <el-card shadow="hover" class="stat-card stat-roll">
          <div class="stat-label">辊道预警</div>
          <div class="stat-value stat-warn">{{ curStats.roll['预警'] || 0 }}</div>
        </el-card>
      </el-col>
    </el-row>

    <el-card class="table-card" shadow="never">
      <!-- 工具栏 -->
      <div class="toolbar">
        <el-radio-group v-model="filterGroup" size="default" @change="fetchData">
          <el-radio-button value="all">
            全部 <el-tag size="small" round>{{ meta.roll_total || 0 }}</el-tag>
          </el-radio-button>
          <el-radio-button v-for="g in groupList" :key="g" :value="g">
            {{ g }} <el-tag size="small" round>{{ groupCount[g] || 0 }}</el-tag>
          </el-radio-button>
        </el-radio-group>

        <el-radio-group v-model="filterStatus" size="default" @change="fetchData" style="margin-left: 12px">
          <el-radio-button value="all">全部</el-radio-button>
          <el-radio-button value="over">仅超期</el-radio-button>
          <el-radio-button value="warn">仅预警</el-radio-button>
        </el-radio-group>

        <el-input
          v-model="keyword"
          placeholder="搜索编码"
          clearable
          style="width: 150px; margin-left: 8px"
          @input="debounceFetch"
        />

        <el-button plain size="default" @click="handleRefresh" :loading="refreshing" style="margin-left: 8px">
          刷新
        </el-button>
        <el-button type="primary" plain size="default" @click="openImport" style="margin-left: 8px">
          <el-icon><Upload /></el-icon>
          导入映射
        </el-button>
        <el-button type="warning" plain size="default" @click="exportCsv" style="margin-left: auto">
          <el-icon><Download /></el-icon>
          导出 CSV
        </el-button>
      </div>

      <!-- 图例 -->
      <div class="legend">
        <span class="legend-item">
          <i class="dot dot-motor"></i>
          电机字段（理论 {{ meta.motor_cycle || '-' }} 天）
        </span>
        <span class="legend-item">
          <i class="dot dot-roll"></i>
          辊道字段（基准 {{ meta.roll_cycle || '-' }} 天＝{{ meta.roll_cycle_src || '实际更换中位数' }}）
        </span>
        <span class="legend-item" style="margin-left: auto" v-if="currentLine !== '2150'">
          关联键：电机编码 = 辊道编码 + "01"
        </span>
      </div>

      <!-- 数据表格 -->
      <el-table
        :data="rows"
        stripe
        border
        :default-sort="{ prop: 'seq', order: 'ascending' }"
        @sort-change="handleSortChange"
        max-height="60vh"
        :header-cell-style="headerCellStyle"
        :row-class-name="rowClassName"
      >
        <el-table-column prop="grp" label="组" width="70" fixed />
        <el-table-column prop="seq" label="辊道" width="70" sortable="custom" fixed />

        <!-- 电机列组 -->
        <el-table-column label="电机上线日期" prop="motor_upload" width="130" sortable="custom">
          <template #default="{ row }">{{ row.motor_upload?.slice(0, 10) || '—' }}</template>
        </el-table-column>
        <el-table-column label="电机在线(天)" prop="motor_days" width="110" sortable="custom" align="right">
          <template #default="{ row }">
            <span class="num">{{ row.motor_days != null ? row.motor_days.toFixed(1) : '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="电机状态" prop="motor_status" width="100" sortable="custom" align="center">
          <template #default="{ row }">
            <el-tag :type="statusTagType(row.motor_status)" size="small" round>
              {{ row.motor_status || '—' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="电机历史上线" width="110" align="center">
          <template #default="{ row }">
            <span class="hist-link" @click="showHistory(row.motor_code, '电机')">{{ row.motor_hist || '—' }}</span>
          </template>
        </el-table-column>

        <!-- 辊道列组 -->
        <el-table-column label="辊道上线日期" prop="roll_upload" width="130" sortable="custom">
          <template #default="{ row }">{{ row.roll_upload?.slice(0, 10) || '—' }}</template>
        </el-table-column>
        <el-table-column label="辊道在线(天)" prop="roll_days" width="110" sortable="custom" align="right">
          <template #default="{ row }">
            <span class="num">{{ row.roll_days != null ? row.roll_days.toFixed(1) : '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="辊道状态" prop="roll_status" width="100" sortable="custom" align="center">
          <template #default="{ row }">
            <el-tag :type="statusTagType(row.roll_status)" size="small" round>
              {{ row.roll_status || '—' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="辊道历史上线" width="110" align="center">
          <template #default="{ row }">
            <span class="hist-link" @click="showHistory(row.roll_code, '辊道')">{{ row.roll_hist || '—' }}</span>
          </template>
        </el-table-column>

        <!-- 待定列 -->
        <el-table-column label="辊道运行里程" width="110" align="center" sortable="custom" prop="mileage">
          <template #default="{ row }">
            <span v-if="row.mileage != null">{{ row.mileage.toFixed(1) }} km</span>
            <span v-else class="dim">—</span>
          </template>
        </el-table-column>
        <el-table-column label="累计报警" width="90" align="center" sortable="custom" prop="alarm_count">
          <template #default="{ row }">
            <span v-if="row.alarm_count > 0" class="alarm-badge">{{ row.alarm_count }}</span>
            <span v-else class="dim">0</span>
          </template>
        </el-table-column>
        <el-table-column label="最新报警" width="150" align="center" sortable="custom" prop="last_alarm">
          <template #default="{ row }">
            <span v-if="row.last_alarm" class="alarm-time">{{ row.last_alarm.slice(5, 16) }}</span>
            <span v-else class="dim">—</span>
          </template>
        </el-table-column>

        <!-- 编码列 -->
        <el-table-column prop="motor_code" label="电机编码" width="150">
          <template #default="{ row }">
            <span class="code-text">{{ row.motor_code || '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="roll_code" label="辊道编码" width="150">
          <template #default="{ row }">
            <span class="code-text">{{ row.roll_code || '—' }}</span>
          </template>
        </el-table-column>
        <!-- 台账点位列（来自 roller_status_map，可人工校正） -->
        <el-table-column prop="instance_name" label="台账点位" width="170" fixed="right">
          <template #default="{ row }">
            <div class="map-cell">
              <div>
                <span v-if="row.instance_name" class="map-name">{{ row.instance_name }}</span>
                <span v-else class="dim">未映射</span>
                <div v-if="row.attr_id" class="code-text">attr {{ row.attr_id }}</div>
              </div>
              <el-button link type="primary" size="small" @click="openEdit(row)">
                {{ row.map_id ? '编辑' : '关联' }}
              </el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>

      <!-- 底部说明 -->
      <div class="footer-note">
        <span>
          当前 {{ total }} 条 · 辊道本体 {{ meta.roll_total || 0 }} 个 ·
          电机 {{ meta.motor_total || 0 }} 台 ·
          刷新：{{ meta.updated_at || '—' }}
        </span>
        <span v-if="meta.no_motor?.length">
          {{ meta.no_motor.length }} 个辊道无电机记录<template v-if="meta.no_motor.length <= 12">（{{ meta.no_motor.join('、') }}）</template>
        </span>
      </div>
      <div class="data-note">
        辊道运行里程：基于 SCADA 24h 统计（辊径 {{ meta.mileage_params?.diameter_mm || 200 }}mm、有效均速 {{ meta.mileage_params?.effective_rpm || 3.324 }} rpm、运转率 92.4%），
        折合 <b>{{ meta.mileage_params?.km_per_day || 3.01 }} km/天</b> × 在线天数。
        辊道理论周期未维护，此处以<b>实际更换周期中位数 {{ meta.roll_cycle }} 天</b>（{{ meta.roll_cycle_src }}）为基准。
      </div>
    </el-card>

    <!-- 历史上下机记录弹层 -->
    <el-dialog
      v-model="histDialogVisible"
      :title="`历史上下机记录 · ${histLabel} ${histCode}`"
      width="900px"
      top="5vh"
      destroy-on-close
    >
      <el-table :data="histRecords" v-loading="histLoading" stripe border size="small" max-height="60vh">
        <el-table-column type="index" label="#" width="50" />
        <el-table-column prop="entityCode" label="实物编码" width="200">
          <template #default="{ row }">
            <span class="code-text">{{ row.entityCode || '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="上机时间" width="160">
          <template #default="{ row }">{{ (row.uploadTime || '').slice(0, 19) || '—' }}</template>
        </el-table-column>
        <el-table-column label="下机时间" width="160">
          <template #default="{ row }">{{ (row.downloadTime || '').slice(0, 19) || '—' }}</template>
        </el-table-column>
        <el-table-column label="在线(天)" width="90" align="right">
          <template #default="{ row }">
            <span class="num">{{ row.onlineDuration != null ? Number(row.onlineDuration).toFixed(0) : '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="实际周期" width="90" align="right">
          <template #default="{ row }">
            <span class="num">{{ row.actualReplaceCyc != null ? Number(row.actualReplaceCyc).toFixed(0) : '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="80" align="center">
          <template #default="{ row }">
            <el-tag :type="row.isDownload === 1 ? 'info' : 'success'" size="small">
              {{ row.isDownload === 1 ? '已下机' : '在役' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="downloadReasonName" label="下机原因" width="120">
          <template #default="{ row }">{{ row.downloadReasonName || '—' }}</template>
        </el-table-column>
        <el-table-column prop="creatorName" label="上机人" width="100">
          <template #default="{ row }">{{ row.creatorName || '—' }}</template>
        </el-table-column>
      </el-table>
      <div class="hist-footer">共 {{ histRecords.length }} 条记录（含已下机件）</div>
    </el-dialog>

    <!-- 编码映射编辑弹层 -->
    <el-dialog v-model="editVisible" title="编辑台账点位映射" width="480px">
      <div class="edit-context">
        {{ editForm.line }} · {{ editForm.grp }}/{{ editForm.seq }}
      </div>
      <el-form ref="editFormRef" :model="editForm" :rules="editRules" label-width="90px">
        <el-form-item label="台账设备名" prop="instance_name">
          <el-input v-model="editForm.instance_name" placeholder="如 LcRt25 / R2150G1-1M1" />
        </el-form-item>
        <el-form-item label="attr_id" prop="attr_id">
          <el-input v-model="editForm.attr_id" placeholder="选填，纯数字电流点位ID" />
        </el-form-item>
        <el-form-item label="辊道编码覆盖" prop="roll_code">
          <el-input v-model="editForm.roll_code" placeholder="留空则用 EHM 原始编码" />
        </el-form-item>
        <el-form-item label="电机编码覆盖" prop="motor_code">
          <el-input v-model="editForm.motor_code" placeholder="留空则用 EHM 原始编码" />
        </el-form-item>
        <el-form-item label="备注" prop="description">
          <el-input v-model="editForm.description" type="textarea" :rows="2" maxlength="255" show-word-limit />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button v-if="editingId" type="danger" plain @click="handleDeleteMap">删除映射</el-button>
        <el-button type="primary" :loading="saving" @click="handleSaveMap">保存</el-button>
      </template>
    </el-dialog>

    <!-- 批量导入映射弹层 -->
    <el-dialog v-model="importVisible" title="批量导入编码映射" width="680px">
      <div class="import-toolbar">
        <el-radio-group v-model="importMode">
          <el-radio value="skip">已存在则跳过</el-radio>
          <el-radio value="overwrite">已存在则覆盖</el-radio>
        </el-radio-group>
        <el-button size="small" @click="fileInputRef?.click()">选择 CSV/TXT 文件</el-button>
        <input ref="fileInputRef" type="file" accept=".csv,.txt" style="display: none" @change="handleFile" />
      </div>
      <el-input
        v-model="importText"
        type="textarea"
        :rows="8"
        placeholder="每行列序：产线、组、序号、台账设备名、attr_id、描述（后三列可省）。支持制表符/逗号分隔，首行表头自动跳过。&#10;例：1#ESP&#9;G1&#9;12&#9;LcRt12&#9;133&#9;1#ESP层冷G1第12台"
      />
      <div class="import-preview" v-if="importText.trim()">
        <el-tag type="success">可导入 {{ importParsed.rows.length }} 行</el-tag>
        <el-tag v-if="importParsed.errors.length" type="danger" style="margin-left: 8px">
          格式不符 {{ importParsed.errors.length }} 行
        </el-tag>
        <div v-if="importParsed.errors.length" class="import-errors">
          <div v-for="(e, i) in importParsed.errors.slice(0, 5)" :key="i">{{ e }}</div>
          <div v-if="importParsed.errors.length > 5">…共 {{ importParsed.errors.length }} 条</div>
        </div>
      </div>
      <template #footer>
        <el-button @click="importVisible = false">取消</el-button>
        <el-button type="primary" :loading="importing" :disabled="!importParsed.rows.length" @click="handleImport">
          导入 {{ importParsed.rows.length }} 行
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted } from 'vue'
import { Download, Upload } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import type { FormInstance, FormRules } from 'element-plus'
import {
  getRollerStatusOverview,
  getRollerStatusHistory,
  createRollerStatusMap,
  updateRollerStatusMap,
  deleteRollerStatusMap,
  importRollerStatusMap,
} from '@/api/dashboard'
import type {
  RollerStatusRow,
  RollerStatusMeta,
  RollerHistoryRecord,
  RollerStatusMapPayload,
} from '@/api/dashboard'

// ==================== 状态 ====================

const LINE_OPTIONS = ['1#ESP', '2#ESP', '3#ESP', '4#ESP', '5#ESP', '2150']
const LINE_STORAGE_KEY = 'roller-status-line'
const storedLine = localStorage.getItem(LINE_STORAGE_KEY)
const currentLine = ref<string>(LINE_OPTIONS.includes(storedLine || '') ? (storedLine as string) : '1#ESP')

const loading = ref(false)
const refreshing = ref(false)
const rows = ref<RollerStatusRow[]>([])
const meta = ref<Partial<RollerStatusMeta>>({})
const groupList = ref<string[]>([])
const groupCount = ref<Record<string, number>>({})
const statsAll = ref<{ total: number; motor: Record<string, number>; roll: Record<string, number> }>({
  total: 0, motor: {}, roll: {},
})
const curStats = ref<{ total: number; motor: Record<string, number>; roll: Record<string, number> }>({
  total: 0, motor: {}, roll: {},
})
const total = ref(0)

const filterGroup = ref('all')
const filterStatus = ref('all')
const keyword = ref('')
const sortProp = ref('seq')
const sortOrder = ref<'ascending' | 'descending'>('ascending')

// 历史弹层
const histDialogVisible = ref(false)
const histLoading = ref(false)
const histCode = ref('')
const histLabel = ref('')
const histRecords = ref<RollerHistoryRecord[]>([])

// ==================== 数据加载 ====================

let debounceTimer: ReturnType<typeof setTimeout> | null = null

function debounceFetch() {
  if (debounceTimer) clearTimeout(debounceTimer)
  debounceTimer = setTimeout(() => fetchData(), 350)
}

async function fetchData(force = false) {
  const isFirst = !rows.value.length
  if (isFirst) loading.value = true

  try {
    const params: Record<string, string> = {
      line: currentLine.value,
      group: filterGroup.value,
      status: filterStatus.value,
      sort: sortProp.value,
      order: sortOrder.value === 'ascending' ? 'asc' : 'desc',
    }
    if (keyword.value.trim()) params.kw = keyword.value.trim()
    if (force) params._t = String(Date.now())

    const res = await getRollerStatusOverview(params)
    const d = res.data
    rows.value = d.rows
    meta.value = d.meta
    groupList.value = d.groups.list
    groupCount.value = d.groups.count
    statsAll.value = d.stats_all
    curStats.value = d.stats
    total.value = d.total
  } catch {
    // Keep existing data on error
  } finally {
    loading.value = false
    refreshing.value = false
  }
}

async function handleRefresh() {
  refreshing.value = true
  await fetchData(true)
}

function handleLineChange(line: string | number | boolean | undefined) {
  const value = String(line ?? '1#ESP')
  localStorage.setItem(LINE_STORAGE_KEY, value)
  filterGroup.value = 'all'
  fetchData()
}

function handleSortChange({ prop, order }: any) {
  sortProp.value = prop || 'seq'
  sortOrder.value = order || 'ascending'
  fetchData()
}

// ==================== 历史下钻 ====================

async function showHistory(nodeCode: string | null, label: string) {
  if (!nodeCode) return
  histCode.value = nodeCode
  histLabel.value = label
  histDialogVisible.value = true
  histLoading.value = true
  histRecords.value = []
  try {
    const res = await getRollerStatusHistory(nodeCode, 'node')
    histRecords.value = res.data.records
  } catch {
    histRecords.value = []
  } finally {
    histLoading.value = false
  }
}

// ==================== CSV 导出 ====================

function exportCsv() {
  const params = new URLSearchParams({
    line: currentLine.value,
    group: filterGroup.value,
    status: filterStatus.value,
    sort: sortProp.value,
    order: sortOrder.value === 'ascending' ? 'asc' : 'desc',
  })
  if (keyword.value.trim()) params.set('kw', keyword.value.trim())
  // 通过 a 标签触发下载（走后端 utf-8-sig CSV）
  const a = document.createElement('a')
  a.href = `/api/roller-status/export.csv?${params.toString()}`
  a.download = `roll_monitor_${currentLine.value}_${filterGroup.value === 'all' ? '全部' : filterGroup.value}.csv`
  a.click()
}

// ==================== 辅助方法 ====================

const STATUS_TAG_MAP: Record<string, string> = {
  '正常': 'success',
  '预警': 'warning',
  '超期': 'danger',
}

function statusTagType(status: string | null): string {
  if (!status) return 'info'
  return STATUS_TAG_MAP[status] || 'info'
}

function headerCellStyle({ columnIndex }: any) {
  // 电机列 index 2-5 → 橙底；辊道列 index 6-9 → 蓝底
  if (columnIndex >= 2 && columnIndex <= 5) return { background: '#fff4e8', color: '#333' }
  if (columnIndex >= 6 && columnIndex <= 9) return { background: '#eaf3ff', color: '#333' }
  return { background: '#fafafa', color: '#333' }
}

function rowClassName({ rowIndex }: any) {
  return rowIndex % 2 === 0 ? '' : 'stripe-row'
}

// ==================== 编码映射维护 ====================

const editVisible = ref(false)
const saving = ref(false)
const editingId = ref<number | null>(null)
const editFormRef = ref<FormInstance>()
const editForm = reactive({
  line: '', grp: '', seq: 0,
  instance_name: '', attr_id: '', roll_code: '', motor_code: '', description: '',
})
const editRules: FormRules = {
  instance_name: [{ max: 64, message: '不超过 64 字符', trigger: 'blur' }],
  attr_id: [{ pattern: /^\d*$/, message: 'attr_id 必须为纯数字', trigger: 'blur' }],
  description: [{ max: 255, message: '不超过 255 字符', trigger: 'blur' }],
}

const extractError = (e: any): string =>
  e?.response?.data?.message || e?.message || '操作失败'

function openEdit(row: RollerStatusRow) {
  editingId.value = row.map_id ?? null
  editForm.line = row.line || currentLine.value
  editForm.grp = row.grp
  editForm.seq = row.seq
  editForm.instance_name = row.instance_name || ''
  editForm.attr_id = row.attr_id || ''
  editForm.roll_code = row.roll_code || ''
  editForm.motor_code = row.motor_code || ''
  editForm.description = row.map_description || ''
  editVisible.value = true
}

async function handleSaveMap() {
  if (!editFormRef.value) return
  await editFormRef.value.validate(async (valid) => {
    if (!valid) return
    saving.value = true
    try {
      const payload: RollerStatusMapPayload = {
        line: editForm.line, grp: editForm.grp, seq: editForm.seq,
        instance_name: editForm.instance_name, attr_id: editForm.attr_id,
        roll_code: editForm.roll_code, motor_code: editForm.motor_code,
        description: editForm.description,
      }
      if (editingId.value === null) {
        await createRollerStatusMap(payload)
        ElMessage.success('映射已新增')
      } else {
        await updateRollerStatusMap(editingId.value, payload)
        ElMessage.success('映射已保存')
      }
      editVisible.value = false
      await fetchData()
    } catch (e: any) {
      ElMessage.error(`保存失败：${extractError(e)}`)
    } finally {
      saving.value = false
    }
  })
}

async function handleDeleteMap() {
  if (editingId.value === null) return
  try {
    await ElMessageBox.confirm('确认删除该映射？删除后该辊道将回到未映射状态', '删除确认', { type: 'warning' })
  } catch { return }
  try {
    await deleteRollerStatusMap(editingId.value)
    ElMessage.success('删除成功')
    editVisible.value = false
    await fetchData()
  } catch (e: any) {
    ElMessage.error(`删除失败：${extractError(e)}`)
  }
}

// 批量导入
const importVisible = ref(false)
const importing = ref(false)
const importMode = ref<'skip' | 'overwrite'>('skip')
const importText = ref('')
const fileInputRef = ref<HTMLInputElement>()

// 列序：产线/组/序号/台账名/attr_id/描述（后三可省）
const importParsed = computed(() => {
  const rows: RollerStatusMapPayload[] = []
  const errors: string[] = []
  const lines = importText.value.split(/\r?\n/).map(l => l.trim()).filter(l => l)
  lines.forEach((line, idx) => {
    const cells = (line.includes('\t') ? line.split('\t') : line.split(',')).map(c => c.trim())
    if (idx === 0 && /产线|line/i.test(cells[0])) return
    const [l, grp, seq, instance_name, attr_id, description] = cells
    if (!l || !grp || !/^\d+$/.test(seq || '')) {
      errors.push(`第 ${idx + 1} 行格式不符（需：产线、组、纯数字序号）：${line.slice(0, 60)}`)
      return
    }
    rows.push({ line: l, grp, seq: parseInt(seq), instance_name: instance_name || '', attr_id: attr_id || '', description: description || '' })
  })
  return { rows, errors }
})

function openImport() {
  importText.value = ''
  importMode.value = 'skip'
  importVisible.value = true
}

function handleFile(e: Event) {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  const reader = new FileReader()
  reader.onload = () => { importText.value = String(reader.result || '').replace(/^\uFEFF/, '') }
  reader.readAsText(file, 'utf-8')
  input.value = ''
}

async function handleImport() {
  if (!importParsed.value.rows.length) return
  importing.value = true
  try {
    const res = await importRollerStatusMap(importParsed.value.rows, importMode.value)
    const d = res.data
    ElMessage.success(`导入完成：新增 ${d.inserted}、覆盖 ${d.updated}、跳过 ${d.skipped}${d.failed ? `、失败 ${d.failed}` : ''}`)
    if (d.errors?.length) ElMessage.warning(d.errors[0])
    importVisible.value = false
    await fetchData()
  } catch (e: any) {
    ElMessage.error(`导入失败：${extractError(e)}`)
  } finally {
    importing.value = false
  }
}

// ==================== 生命周期 ====================

onMounted(() => fetchData())
</script>

<style scoped>
.roller-status { padding: 0; }
.line-switch-bar { display: flex; align-items: center; gap: 10px; margin-bottom: 12px; }
.line-switch-label { font-size: 13px; color: #666; font-weight: 600; }
.line-tip { font-size: 12px; color: #d68a00; }
.stat-row { margin-bottom: 16px; }
.stat-card { text-align: center; }
.stat-card.stat-motor { border-top: 3px solid #ff7a00; }
.stat-card.stat-roll { border-top: 3px solid #409eff; }
.stat-label { font-size: 13px; color: #888; margin-bottom: 4px; }
.stat-value { font-size: 28px; font-weight: 700; font-family: Consolas, Menlo, monospace; }
.stat-over { color: #d83232; }
.stat-warn { color: #d68a00; }
.toolbar { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
.legend { display: flex; align-items: center; gap: 16px; font-size: 12px; color: #666; padding: 8px 0; margin-bottom: 8px; border-bottom: 1px solid #eee; }
.legend-item { display: flex; align-items: center; gap: 4px; }
.dot { display: inline-block; width: 10px; height: 10px; border-radius: 2px; }
.dot-motor { background: #fff4e8; border: 1px solid #ff7a00; }
.dot-roll { background: #eaf3ff; border: 1px solid #409eff; }
.num { font-family: Consolas, Menlo, monospace; }
.dim { color: #bbb; }
.hist-link { color: #ff7a00; text-decoration: underline; cursor: pointer; }
.code-text { font-size: 11px; color: #999; font-family: Consolas, Menlo, monospace; }
.footer-note { display: flex; gap: 16px; flex-wrap: wrap; font-size: 12px; color: #888; padding: 10px 0 4px; border-top: 1px solid #eee; margin-top: 12px; }
.data-note { padding: 8px 12px; background: #fffbf0; border: 1px solid #ffe9b8; border-radius: 4px; font-size: 12px; color: #8a6d00; margin-top: 8px; }
.data-note b { color: #d68a00; }
.hist-footer { padding: 10px 0; font-size: 12px; color: #999; }
.alarm-badge { display: inline-block; background: #fff1f0; color: #d83232; padding: 2px 8px; border-radius: 10px; font-weight: 600; font-family: Consolas, Menlo, monospace; }
.alarm-time { font-size: 12px; color: #666; font-family: Consolas, Menlo, monospace; }
.map-cell { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
.map-name { font-size: 12px; color: #303133; font-weight: 600; }
.edit-context { padding: 8px 12px; background: #f5f7fa; border-radius: 4px; margin-bottom: 14px; font-size: 13px; color: #606266; font-family: Consolas, Menlo, monospace; }
.import-toolbar { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
.import-preview { margin-top: 12px; }
.import-errors { margin-top: 8px; max-height: 120px; overflow-y: auto; font-size: 12px; color: #f56c6c; line-height: 1.6; }
</style>
