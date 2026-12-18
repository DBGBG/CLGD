<template>
  <div class="dashboard">
    <!-- 产线切换 -->
    <div class="line-switch-bar">
      <span class="line-switch-label">产线</span>
      <el-radio-group v-model="currentLine" size="default" @change="handleLineChange">
        <el-radio-button v-for="line in lineOptions" :key="line" :value="line">{{ line }}</el-radio-button>
      </el-radio-group>
      <span v-if="currentLine !== '1#ESP' && currentLine !== '2150'" class="line-switch-tip">{{ currentLine }} 产线点位待接入，电流显示为 - 属正常</span>
    </div>

    <!-- 顶部统计卡片 -->
    <el-row :gutter="12" class="stat-row">
      <!-- 设备统计 -->
      <el-col :xs="24" :sm="12" :lg="5">
        <el-card class="stat-card" shadow="hover" :body-style="{ padding: '12px' }">
          <div class="card-title">设备统计</div>
          <div class="equip-stats">
            <div class="equip-row">
              <div class="equip-item">
                <span class="equip-label">辊道组</span>
                <span class="equip-value">{{ equipStats.totalGroups }}</span>
              </div>
              <div class="equip-item">
                <span class="equip-label">辊道组</span>
                <span class="equip-value">{{ equipStats.faultGroups }}</span>
              </div>
              <div class="equip-item">
                <span class="equip-label">辊道组</span>
                <span class="equip-value">{{ equipStats.normalGroups }}</span>
              </div>
            </div>
            <div class="equip-row">
              <div class="equip-item">
                <span class="equip-label">辊道总数</span>
                <span class="equip-value">{{ equipStats.totalRollers }}</span>
              </div>
              <div class="equip-item">
                <span class="equip-label red">辊道故障</span>
                <span class="equip-value red">{{ equipStats.faultRollers }}</span>
              </div>
              <div class="equip-item">
                <span class="equip-label">辊道正常</span>
                <span class="equip-value">{{ equipStats.normalRollers }}</span>
              </div>
            </div>
          </div>
        </el-card>
      </el-col>

      <!-- 报警统计 -->
      <el-col :xs="24" :sm="12" :lg="6">
        <el-card class="stat-card" shadow="hover" :body-style="{ padding: '12px' }">
          <div class="card-title">
            <span>报警统计</span>
            <div class="rank-tabs">
              <span
                v-for="tab in rankTabs"
                :key="'stat-' + tab.value"
                class="rank-tab"
                :class="{ active: alarmStatPeriod === tab.value }"
                @click="switchAlarmStatPeriod(tab.value)"
              >{{ tab.label }}</span>
            </div>
          </div>
          <div class="alarm-chart" ref="alarmChartRef"></div>
        </el-card>
      </el-col>

      <!-- 报警排行前五 -->
      <el-col :xs="24" :sm="12" :lg="7">
        <el-card class="stat-card" shadow="hover" :body-style="{ padding: '12px' }">
          <div class="card-title">
            <span>报警排行前五</span>
            <div class="rank-tabs">
              <span
                v-for="tab in rankTabs"
                :key="tab.value"
                class="rank-tab"
                :class="{ active: rankPeriod === tab.value }"
                @click="switchRankPeriod(tab.value)"
              >{{ tab.label }}</span>
            </div>
          </div>
          <div class="rank-list" v-if="alarmRankList.length > 0">
            <div v-for="(item, index) in alarmRankList" :key="item.instance_name" class="rank-item">
              <span class="rank-badge" :class="'rank-' + (index + 1)">{{ index + 1 }}</span>
              <span class="rank-name">{{ item.instance_name }}</span>
              <div class="rank-tags">
                <el-tag v-if="item.trip_count > 0" size="small" type="danger" class="rank-tag">跳闸{{ item.trip_count }}</el-tag>
                <el-tag v-if="item.block_count > 0" size="small" type="warning" class="rank-tag">卡阻{{ item.block_count }}</el-tag>
                <el-tag v-if="item.warn_count > 0" size="small" type="info" class="rank-tag">预警{{ item.warn_count }}</el-tag>
              </div>
              <span class="rank-count">{{ item.total_count }}<small>次</small></span>
            </div>
          </div>
          <div v-else class="rank-empty">暂无数据</div>
        </el-card>
      </el-col>

      <!-- 更换统计 -->
      <el-col :xs="24" :sm="12" :lg="6">
        <el-card class="stat-card" shadow="hover" :body-style="{ padding: '12px 14px' }">
          <div class="card-title">更换统计</div>
          <div class="replace-grid">
            <div class="replace-section">
              <div class="replace-section-title">辊道</div>
              <div class="replace-row">
                <span class="replace-row-label">更换</span>
                <span class="replace-row-value">{{ replaceStats.channelReplaced }}</span>
              </div>
              <div class="replace-row">
                <span class="replace-row-label">预警/超期</span>
                <span class="replace-row-value accent">{{ replaceStats.channelSuggest }}</span>
              </div>
            </div>
            <div class="replace-divider"></div>
            <div class="replace-section">
              <div class="replace-section-title">电机</div>
              <div class="replace-row">
                <span class="replace-row-label">更换</span>
                <span class="replace-row-value">{{ replaceStats.motorReplaced }}</span>
              </div>
              <div class="replace-row">
                <span class="replace-row-label">预警/超期</span>
                <span class="replace-row-value accent">{{ replaceStats.motorSuggest }}</span>
              </div>
            </div>
          </div>
        </el-card>
      </el-col>
    </el-row>

    <!-- 组转速监测 -->
    <el-card class="speed-monitor" shadow="hover" :body-style="{ padding: '16px' }" style="margin-bottom: 16px;">
      <div class="monitor-header">
        <span class="monitor-title">组转速监测</span>
      </div>
      <div class="speed-groups">
        <div v-for="item in speedData" :key="item.group" class="speed-item">
          <div class="speed-group-name">{{ item.group }}</div>
          <div class="speed-value" :class="{ 'speed-low': item.speed < 20 }">
            {{ item.speed.toFixed(1) }}
          </div>
          <div class="speed-unit">r/min</div>
        </div>
      </div>
    </el-card>

    <!-- 三维辊道展示（暂时注释） -->
    <!-- <el-card class="roller-3d-monitor" shadow="hover" :body-style="{ padding: '16px' }" style="margin-bottom: 16px;">
      <div class="monitor-header">
        <span class="monitor-title">层冷辊道三维状态</span>
      </div>
      <Roller3D />
    </el-card> -->

    <!-- 辊道电机电流监测 -->
    <el-card class="current-monitor" shadow="hover" :body-style="{ padding: '16px' }">
      <div class="monitor-header">
        <span class="monitor-title">辊道电机电流监测</span>
        <span style="font-size: 12px; color: #909399;">点击辊道查看历史曲线</span>
      </div>
      <div class="roller-groups" v-loading="loading">
        <div v-for="group in rollerGroups" :key="group.name" class="roller-group">
          <div class="group-badge">{{ groupLabel(group.name) }}</div>
          <div class="roller-grid">
            <div
              v-for="roller in group.rollers"
              :key="roller.id"
              class="roller-item"
              :class="{ 'has-warning': roller.current > (roller.high_threshold || 6.0), 'is-offline': !roller.attr_id }"
              :title="roller.attr_id ? (roller.desc || roller.instance_name) : `${roller.instance_name}（点位待接入）`"
              @click="roller.attr_id && router.push({ path: '/history', query: { rollerIds: String(roller.id) } })"
            >
              <div class="roller-num">{{ roller.seq ?? roller.id }}</div>
              <div class="roller-current">{{ roller.current !== null && roller.current !== undefined ? roller.current.toFixed(2) : '-' }}</div>
            </div>
          </div>
        </div>
      </div>
    </el-card>

    <!-- 月度分析报告 -->
    <el-card class="report-monitor" shadow="hover" :body-style="{ padding: '16px' }" style="margin-top: 16px;">
      <div class="monitor-header">
        <span class="monitor-title">月度分析报告</span>
      </div>
      <el-table
        :data="reportList"
        size="small"
        v-loading="reportLoading"
        empty-text="暂无报告"
        style="width: 100%;"
      >
        <el-table-column prop="month" label="月份" width="100" />
        <el-table-column label="文件大小" width="120">
          <template #default="{ row }">
            {{ row.size > 1024 ? Math.round(row.size / 1024) + ' KB' : row.size + ' B' }}
          </template>
        </el-table-column>
        <el-table-column label="生成时间" width="170">
          <template #default="{ row }">
            {{ row.createdAt ? new Date(row.createdAt).toLocaleString('zh-CN') : '-' }}
          </template>
        </el-table-column>
        <el-table-column label="操作">
          <template #default="{ row }">
            <el-button
              v-if="row.hasDocx"
              type="primary"
              size="small"
              plain
              @click="handleDownload(row)"
            >下载 DOCX</el-button>
            <el-button
              v-if="row.hasMd"
              type="info"
              size="small"
              plain
              @click="handlePreview(row)"
            >预览</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 报告预览弹窗 -->
    <el-dialog
      v-model="previewVisible"
      :title="previewTitle"
      width="80%"
      top="5vh"
      :close-on-click-modal="true"
    >
      <div v-loading="previewLoading" class="report-preview-content" v-html="previewHtml"></div>
      <template #footer>
        <el-button @click="previewVisible = false">关闭</el-button>
        <el-button
          v-if="previewCurrentFile"
          type="primary"
          @click="handleDownload({ filename: previewCurrentFile })"
        >下载完整 DOCX</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import * as echarts from 'echarts'
import {
  getEquipmentStats,
  getAlarmStats,
  getAlarmRank,
  getReplaceStats,
  getCurrentData,
  getSpeedData,
  getReportList,
  downloadReportUrl,
  previewReport,
} from '@/api/dashboard'
import type { EquipmentStats, AlarmStats, AlarmRankItem, ReplaceStats, ReportFile, LineType } from '@/api/dashboard'
// import Roller3D from '@/components/Roller3D.vue'

const router = useRouter()

// 产线选择（持久化到 localStorage，默认 1#ESP；旧值 ESP 兼容迁移）
const LINE_STORAGE_KEY = 'dashboard-line'
const lineOptions: LineType[] = ['1#ESP', '2#ESP', '3#ESP', '4#ESP', '5#ESP', '2150']
const storedLine = localStorage.getItem(LINE_STORAGE_KEY)
const initialLine: LineType = storedLine === 'ESP' ? '1#ESP'
  : (lineOptions.includes(storedLine as LineType) ? (storedLine as LineType) : '1#ESP')
const currentLine = ref<LineType>(initialLine)

const handleLineChange = (line: string | number | boolean | undefined) => {
  const value: LineType = lineOptions.includes(line as LineType) ? (line as LineType) : '1#ESP'
  localStorage.setItem(LINE_STORAGE_KEY, value)
  fetchEquipmentStats()
  fetchCurrentData()
  fetchSpeedData()
  fetchReplaceStats()
}

const loading = ref(false)
const alarmChartRef = ref<HTMLDivElement>()
const ringChannelRef = ref<HTMLDivElement>()
const ringMotorRef = ref<HTMLDivElement>()
let alarmChart: echarts.ECharts | null = null
let ringChannelChart: echarts.ECharts | null = null
let ringMotorChart: echarts.ECharts | null = null
let refreshTimer: ReturnType<typeof setInterval> | null = null
let currentFetching = false
let lastSpeedFetch = 0

// 电流刷新间隔(ms)：URL ?refresh= 优先，其次环境变量，默认 1000（1 秒）
const getCurrentRefreshMs = () => {
  const q = Number(new URLSearchParams(window.location.search).get('refresh'))
  if (Number.isFinite(q) && q >= 200 && q <= 60000) return q
  const envVal = Number(import.meta.env.VITE_CURRENT_REFRESH_MS)
  if (Number.isFinite(envVal) && envVal >= 200 && envVal <= 60000) return envVal
  return 1000
}

// 设备统计数据
const equipStats = ref<EquipmentStats>({
  totalGroups: 0,
  faultGroups: 0,
  normalGroups: 0,
  totalRollers: 0,
  faultRollers: 0,
  normalRollers: 0,
})

// 报警统计数据
const alarmStats = ref<AlarmStats>({
  total: 0,
  pending: 0,
  processed: 0,
  ignored: 0,
})
const alarmStatPeriod = ref('month')

// 更换统计数据
const replaceStats = ref<ReplaceStats>({
  monthlyReplace: 0,
  replaceRollers: 0,
  channelReplaced: 0,
  channelSuggest: 140,
  channelRate: 0,
  motorReplaced: 0,
  motorSuggest: 55,
  motorRate: 0,
})

// 报警排行数据
const alarmRankList = ref<AlarmRankItem[]>([])
const rankPeriod = ref('day')
const rankTabs = [
  { label: '当日', value: 'day' },
  { label: '当周', value: 'week' },
  { label: '当月', value: 'month' },
]

const fetchAlarmRank = async () => {
  try {
    const res = await getAlarmRank(rankPeriod.value, currentLine.value === '2150' ? '2150' : undefined) as any
    if (res.data) {
      alarmRankList.value = res.data
    }
  } catch (error) {
    console.error('获取报警排行失败:', error)
  }
}

const switchRankPeriod = (period: string) => {
  rankPeriod.value = period
  fetchAlarmRank()
}

// 辊道组数据
interface RollerItem {
  id: number
  seq?: number
  desc?: string
  attr_id: number
  instance_name: string
  current: number
  high_threshold?: number | null
}

interface RollerGroup {
  name: string
  rollers: RollerItem[]
}

const rollerGroups = ref<RollerGroup[]>([])

// 组徽章显示名：2150JQ{n} → n#卷取机，其余沿用组名
const groupLabel = (name: string) => {
  const m = /^2150JQ(\d+)$/.exec(name)
  return m ? `${m[1]}#卷取机` : name
}

// 转速数据
interface SpeedItem {
  group: string
  instance_name: string
  attr_id: number
  speed: number
}

const speedData = ref<SpeedItem[]>([])

// 月度报告数据
const reportList = ref<ReportFile[]>([])
const reportLoading = ref(false)
const previewVisible = ref(false)
const previewLoading = ref(false)
const previewHtml = ref('')
const previewTitle = ref('')
const previewCurrentFile = ref('')

const fetchReportList = async () => {
  try {
    reportLoading.value = true
    const res = await getReportList() as any
    if (res.data) {
      reportList.value = res.data
    }
  } catch (e) {
    console.error('获取报告列表失败:', e)
  } finally {
    reportLoading.value = false
  }
}

const handleDownload = (row: { filename: string }) => {
  const url = downloadReportUrl(row.filename)
  const a = document.createElement('a')
  a.href = url
  a.download = row.filename
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
}

const renderMdToHtml = (md: string): string => {
  let html = md
    // 转义 HTML
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    // 标题
    .replace(/^### (.+)$/gm, '<h3>$1</h3>')
    .replace(/^## (.+)$/gm, '<h2>$1</h2>')
    .replace(/^# (.+)$/gm, '<h1>$1</h1>')
    // 粗体和斜体
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/\*(.+?)\*/g, '<em>$1</em>')
    // 分隔线
    .replace(/^---$/gm, '<hr/>')
    // 列表项
    .replace(/^- (.+)$/gm, '<li>$1</li>')
    // 水平线
    .replace(/\n{2,}/g, '</p><p>')
  // 处理表格
  const lines = html.split('\n')
  const result: string[] = []
  let inTable = false
  let tableRows: string[] = []
  for (const line of lines) {
    if (line.trim().startsWith('|') && line.trim().endsWith('|')) {
      if (!inTable) {
        inTable = true
        tableRows = []
      }
      tableRows.push(line.trim())
    } else {
      if (inTable) {
        inTable = false
        result.push(renderTable(tableRows))
        tableRows = []
      }
      result.push(line)
    }
  }
  if (inTable && tableRows.length) {
    result.push(renderTable(tableRows))
  }
  return '<div>' + result.join('\n') + '</div>'
}

const renderTable = (rows: string[]): string => {
  if (rows.length < 3) return rows.join('\n')
  const headers = rows[0].split('|').slice(1, -1).map(c => c.trim())
  const bodyRows = rows.slice(2)
  let html = '<table><thead><tr>'
  for (const h of headers) {
    html += `<th>${h}</th>`
  }
  html += '</tr></thead><tbody>'
  for (const row of bodyRows) {
    const cells = row.split('|').slice(1, -1).map(c => c.trim())
    html += '<tr>'
    for (const c of cells) {
      html += `<td>${c}</td>`
    }
    html += '</tr>'
  }
  html += '</tbody></table>'
  return html
}

const handlePreview = async (row: ReportFile) => {
  const targetFile = row.hasDocx ? row.filename : (row.mdFilename || row.filename)
  previewTitle.value = `${row.month} 月度报告预览`
  previewCurrentFile.value = row.hasDocx ? row.filename : ''
  previewVisible.value = true
  previewLoading.value = true
  previewHtml.value = ''
  try {
    const res = await previewReport(targetFile) as any
    if (res.data?.available && res.data.content) {
      previewHtml.value = renderMdToHtml(res.data.content)
    } else {
      previewHtml.value = '<p style="color: #999; text-align: center;">暂无预览内容，请下载 DOCX 查看完整报告</p>'
    }
  } catch (e) {
    previewHtml.value = '<p style="color: #f56c6c;">预览加载失败</p>'
  } finally {
    previewLoading.value = false
  }
}

// 获取设备统计
const fetchEquipmentStats = async () => {
  try {
    const res = await getEquipmentStats(currentLine.value) as any
    if (res.data) {
      equipStats.value = res.data
    }
  } catch (error) {
    console.error('获取设备统计失败:', error)
  }
}

// 获取报警统计
const fetchAlarmStats = async () => {
  try {
    const res = await getAlarmStats(alarmStatPeriod.value, currentLine.value === '2150' ? '2150' : undefined) as any
    if (res.data) {
      alarmStats.value = res.data
      updateAlarmChart()
    }
  } catch (error) {
    console.error('获取报警统计失败:', error)
  }
}

const switchAlarmStatPeriod = (period: string) => {
  alarmStatPeriod.value = period
  fetchAlarmStats()
}

// 获取更换统计（产线名与 EHM 一致，直接透传）
const fetchReplaceStats = async () => {
  try {
    const res = await getReplaceStats(currentLine.value) as any
    if (res.data) {
      replaceStats.value = res.data
      updateRingCharts()
    }
  } catch (error) {
    console.error('获取更换统计失败:', error)
  }
}

// 获取辊道电流数据
const fetchCurrentData = async (showLoading = true) => {
  if (currentFetching) return
  currentFetching = true
  try {
    if (showLoading) loading.value = true
    const res = await getCurrentData(currentLine.value) as any
    if (res.data) {
      // 按 group 分组
      const groupMap: Record<string, RollerItem[]> = {}
      Object.values(res.data).forEach((item: any) => {
        const groupName = item.group
        if (!groupMap[groupName]) {
          groupMap[groupName] = []
        }
        groupMap[groupName].push({
          id: item.id,
          seq: item.seq,
          desc: item.desc,
          attr_id: item.attr_id,
          instance_name: item.instance_name,
          current: item.current,
          high_threshold: item.high_threshold,
        })
      })

      // 转换为数组并排序（过滤掉转速组，组名包含 ZS）
      rollerGroups.value = Object.entries(groupMap)
        .filter(([name]) => !name.includes('ZS'))
        .map(([name, rollers]) => ({
          name,
          rollers: rollers.sort((a, b) => (a.seq ?? a.id) - (b.seq ?? b.id)),
        }))
    }
  } catch (error) {
    console.error('获取电流数据失败:', error)
  } finally {
    currentFetching = false
    loading.value = false
  }
}

// 获取转速数据
const fetchSpeedData = async () => {
  try {
    const res = await getSpeedData(currentLine.value) as any
    if (res.data) {
      speedData.value = Object.values(res.data).map((item: any) => ({
        group: item.group,
        instance_name: item.instance_name,
        attr_id: item.attr_id,
        speed: item.speed,
      }))
    }
  } catch (error) {
    console.error('获取转速数据失败:', error)
  }
}

// 初始化更换环形图
const initRingCharts = () => {
  if (ringChannelRef.value) {
    ringChannelChart = echarts.init(ringChannelRef.value)
  }
  if (ringMotorRef.value) {
    ringMotorChart = echarts.init(ringMotorRef.value)
  }
  updateRingCharts()
}

const updateRingCharts = () => {
  const makeOption = (rate: number) => ({
    series: [{
      type: 'pie',
      radius: ['60%', '85%'],
      silent: true,
      label: {
        show: true,
        position: 'center',
        formatter: `${rate}%`,
        fontSize: 13,
        fontWeight: 'bold',
        color: '#333',
      },
      data: [
        { value: rate, itemStyle: { color: '#91cc75' } },
        { value: 100 - rate, itemStyle: { color: '#f0f0f0' } },
      ],
    }],
  })
  ringChannelChart?.setOption(makeOption(replaceStats.value.channelRate))
  ringMotorChart?.setOption(makeOption(replaceStats.value.motorRate))
}

// 初始化报警统计图表
const initAlarmChart = () => {
  if (!alarmChartRef.value) return
  alarmChart = echarts.init(alarmChartRef.value)
  updateAlarmChart()
}

// 更新报警统计图表
const updateAlarmChart = () => {
  if (!alarmChart) return
  
  // 获取按类型分类的数据（如果没有byType则使用兼容模式）
  const byType = alarmStats.value.byType
  const hasByType = byType && byType['跳闸报警']
  
  let pendingData: number[]
  let processedData: number[]
  
  if (hasByType) {
    pendingData = [
      byType!['跳闸报警'].pending,
      byType!['严重跳闸报警'].pending,
      byType!['卡阻报警'].pending,
    ]
    processedData = [
      byType!['跳闸报警'].processed,
      byType!['严重跳闸报警'].processed,
      byType!['卡阻报警'].processed,
    ]
  } else {
    // 兼容旧格式
    pendingData = [alarmStats.value.pending, 0, 0]
    processedData = [alarmStats.value.processed, 0, 0]
  }
  
  const option: echarts.EChartsOption = {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: {
      data: ['未处理', '已处理'],
      top: 0,
      left: 0,
      itemWidth: 12,
      itemHeight: 12,
      textStyle: { color: '#666', fontSize: 10 },
    },
    grid: {
      left: '3%',
      right: '3%',
      bottom: '5%',
      top: '22%',
      containLabel: true,
    },
    xAxis: {
      type: 'category',
      data: ['跳闸报警', '严重跳闸', '卡阻报警'],
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { color: '#666', fontSize: 10, interval: 0 },
    },
    yAxis: {
      type: 'value',
      show: false,
    },
    series: [
      {
        name: '未处理',
        type: 'bar',
        barWidth: 12,
        data: pendingData,
        itemStyle: { color: '#f56c6c', borderRadius: [2, 2, 0, 0] },
        label: { show: true, position: 'top', color: '#333', fontSize: 10 },
      },
      {
        name: '已处理',
        type: 'bar',
        barWidth: 12,
        data: processedData,
        itemStyle: { color: '#67c23a', borderRadius: [2, 2, 0, 0] },
        label: { show: true, position: 'top', color: '#333', fontSize: 10 },
      },
    ],
  }
  alarmChart.setOption(option)
}

onMounted(async () => {
  // 首次加载：获取所有数据
  await Promise.all([
    fetchEquipmentStats(),
    fetchAlarmStats(),
    fetchAlarmRank(),
    fetchReplaceStats(),
    fetchCurrentData(),
    fetchSpeedData(),
    fetchReportList(),
  ])

  // 初始化图表
  initAlarmChart()
  initRingCharts()

  window.addEventListener('resize', () => {
    alarmChart?.resize()
    ringChannelChart?.resize()
    ringMotorChart?.resize()
  })

  // 定时刷新电流数据和转速数据（电流间隔可配置 ?refresh=ms / VITE_CURRENT_REFRESH_MS，默认 1 秒），不显示 loading
  const refreshMs = getCurrentRefreshMs()
  lastSpeedFetch = Date.now()
  refreshTimer = setInterval(() => {
    if (document.hidden) return
    fetchCurrentData(false)
    if (Date.now() - lastSpeedFetch >= 10000) {
      lastSpeedFetch = Date.now()
      fetchSpeedData()
    }
  }, refreshMs)
})

onUnmounted(() => {
  alarmChart?.dispose()
  ringChannelChart?.dispose()
  ringMotorChart?.dispose()
  if (refreshTimer) {
    clearInterval(refreshTimer)
    refreshTimer = null
  }
})
</script>

<style scoped>
.dashboard {
  padding: 0;
}

/* 产线切换 */
.line-switch-bar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 16px;
}

.line-switch-label {
  font-size: 14px;
  font-weight: bold;
  color: #333;
}

.line-switch-tip {
  font-size: 12px;
  color: #e6a23c;
}

.stat-row {
  margin-bottom: 16px;
}

.stat-card {
  height: 200px;
  overflow: hidden;
}

.card-title {
  font-size: 15px;
  font-weight: bold;
  color: #333;
  margin-bottom: 12px;
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.detail-link {
  font-size: 12px;
}

/* 设备统计 */
.equip-stats {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.equip-row {
  display: flex;
  justify-content: space-around;
  text-align: center;
}

.equip-item {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
}

.equip-label {
  font-size: 11px;
  color: #999;
}

.equip-label.red {
  color: #f56c6c;
}

.equip-value {
  font-size: 22px;
  font-weight: bold;
  color: #333;
}

.equip-value.red {
  color: #f56c6c;
}

/* 报警统计 */
.alarm-chart {
  height: 130px;
}

/* 报警排行 */
.rank-tabs {
  display: flex;
  gap: 2px;
}

.rank-tab {
  padding: 2px 8px;
  font-size: 11px;
  border-radius: 3px;
  cursor: pointer;
  color: #666;
  background: #f0f0f0;
  transition: all 0.2s;
}

.rank-tab.active {
  color: #fff;
  background: #409eff;
}

.rank-tab:hover:not(.active) {
  background: #e0e0e0;
}

.rank-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  height: 155px;
  overflow-y: auto;
}

.rank-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 6px;
  border-radius: 4px;
  background: #fafafa;
  transition: background 0.2s;
}

.rank-item:hover {
  background: #f0f2f5;
}

.rank-badge {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  font-weight: bold;
  color: #999;
  background: #eee;
  flex-shrink: 0;
}

.rank-badge.rank-1 {
  color: #fff;
  background: #f56c6c;
}

.rank-badge.rank-2 {
  color: #fff;
  background: #e6a23c;
}

.rank-badge.rank-3 {
  color: #fff;
  background: #409eff;
}

.rank-name {
  font-size: 13px;
  font-weight: 500;
  color: #333;
  min-width: 60px;
}

.rank-tags {
  display: flex;
  gap: 3px;
  flex: 1;
  flex-wrap: wrap;
}

.rank-tag {
  font-size: 10px;
}

.rank-count {
  font-size: 16px;
  font-weight: bold;
  color: #f56c6c;
  margin-left: auto;
  flex-shrink: 0;
}

.rank-count small {
  font-size: 10px;
  font-weight: normal;
  color: #999;
  margin-left: 1px;
}

.rank-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 155px;
  color: #c0c4cc;
  font-size: 13px;
}

/* 更换统计 */
.replace-grid {
  display: flex;
  align-items: stretch;
  gap: 0;
  height: 110px;
}

.replace-section {
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: flex-start;
  gap: 6px;
  padding: 4px 8px;
}

.replace-section-title {
  font-size: 12px;
  font-weight: bold;
  color: #606266;
  padding-bottom: 6px;
  border-bottom: 2px solid #409eff;
  margin-bottom: 2px;
}

.replace-divider {
  width: 1px;
  background: #ebeef5;
  margin: 8px 0;
}

.replace-row {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 6px;
}

.replace-row-label {
  font-size: 11px;
  color: #909399;
  white-space: nowrap;
}

.replace-row-value {
  font-size: 20px;
  font-weight: bold;
  color: #303133;
  line-height: 1.2;
}

.replace-row-value.accent {
  color: #e6a23c;
}

/* 辊道电机电流监测 */
.current-monitor {
  margin-top: 0;
}

.monitor-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 12px;
  padding-bottom: 12px;
  border-bottom: 1px solid #ebeef5;
}

.monitor-title {
  font-size: 15px;
  font-weight: bold;
  color: #333;
}

.roller-groups {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.roller-group {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}

.group-badge {
  min-width: 36px;
  height: 36px;
  padding: 0 8px;
  box-sizing: border-box;
  background: linear-gradient(135deg, #67c23a, #85ce61);
  border-radius: 18px;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  font-weight: bold;
  font-size: 12px;
  flex-shrink: 0;
  margin-top: 2px;
  white-space: nowrap;
}

.roller-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  flex: 1;
}

.roller-item {
  width: 56px;
  border: 1px solid #dcdfe6;
  border-radius: 4px;
  padding: 3px 2px;
  text-align: center;
  background: #fff;
  transition: all 0.3s;
  flex-shrink: 0;
}

.roller-item:hover {
  border-color: #409eff;
  box-shadow: 0 2px 8px rgba(64, 158, 255, 0.2);
  cursor: pointer;
  transform: translateY(-1px);
}

.roller-item.has-warning {
  border-color: #f56c6c;
  background: #fef0f0;
}

.roller-item.is-offline {
  background: #f5f7fa;
  border-style: dashed;
  cursor: not-allowed;
}

.roller-item.is-offline:hover {
  border-color: #dcdfe6;
  box-shadow: none;
  transform: none;
}

.roller-num {
  font-size: 10px;
  color: #999;
  line-height: 1.2;
}

.roller-current {
  font-size: 12px;
  font-weight: bold;
  color: #333;
  line-height: 1.4;
}

/* 转速监测 */
.speed-monitor {
  margin-top: 0;
}

.speed-groups {
  display: flex;
  gap: 16px;
  flex-wrap: wrap;
}

.speed-item {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 12px 24px;
  border: 1px solid #ebeef5;
  border-radius: 8px;
  background: #f5f7fa;
  min-width: 120px;
}

.speed-group-name {
  font-size: 13px;
  font-weight: bold;
  color: #333;
  margin-bottom: 4px;
}

.speed-value {
  font-size: 24px;
  font-weight: bold;
  color: #409eff;
}

.speed-value.speed-low {
  color: #f56c6c;
}

.speed-unit {
  font-size: 11px;
  color: #999;
  margin-top: 2px;
}

/* 月度报告 */
.report-monitor {
  margin-top: 16px;
}

.report-preview-content {
  max-height: 70vh;
  overflow-y: auto;
  padding: 0 8px;
  font-size: 13px;
  line-height: 1.8;
  color: #333;
}

.report-preview-content :deep(h1) {
  font-size: 20px;
  text-align: center;
  border-bottom: 2px solid #409eff;
  padding-bottom: 8px;
  margin: 16px 0;
}

.report-preview-content :deep(h2) {
  font-size: 16px;
  color: #409eff;
  border-left: 4px solid #409eff;
  padding-left: 10px;
  margin: 20px 0 10px;
}

.report-preview-content :deep(h3) {
  font-size: 14px;
  margin: 14px 0 8px;
}

.report-preview-content :deep(table) {
  width: 100%;
  border-collapse: collapse;
  margin: 10px 0;
  font-size: 12px;
}

.report-preview-content :deep(table th) {
  background: #f5f7fa;
  padding: 6px 10px;
  border: 1px solid #ebeef5;
  font-weight: bold;
  text-align: left;
}

.report-preview-content :deep(table td) {
  padding: 5px 10px;
  border: 1px solid #ebeef5;
}

.report-preview-content :deep(table tr:nth-child(even)) {
  background: #fafafa;
}

.report-preview-content :deep(hr) {
  border: none;
  border-top: 1px solid #ebeef5;
  margin: 16px 0;
}

.report-preview-content :deep(li) {
  margin-left: 20px;
  margin-bottom: 4px;
}

.report-preview-content :deep(strong) {
  color: #303133;
}

.report-preview-content :deep(em) {
  color: #909399;
}
</style>
