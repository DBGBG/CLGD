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
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { Download } from '@element-plus/icons-vue'
import { getRollerStatusOverview, getRollerStatusHistory } from '@/api/dashboard'
import type {
  RollerStatusRow,
  RollerStatusMeta,
  RollerHistoryRecord,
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
</style>
