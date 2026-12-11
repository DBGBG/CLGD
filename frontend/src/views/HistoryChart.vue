<template>
  <div class="history-page">
    <!-- 顶部导航 -->
    <div class="page-header">
      <el-button :icon="ArrowLeft" @click="router.push('/dashboard')">返回主控</el-button>
      <h3 class="page-title">辊道电流历史曲线分析</h3>
    </div>

    <!-- 工具栏 -->
    <div class="toolbar">
      <el-select
        v-model="selectedRollerIds"
        multiple
        collapse-tags
        collapse-tags-tooltip
        :max-collapse-tags="5"
        filterable
        placeholder="选择辊道"
        style="flex: 1; min-width: 240px;"
      >
        <el-option-group v-for="group in rollerOptions" :key="group.groupName" :label="groupLabel(group.groupName)">
          <el-option
            v-for="r in group.rollers"
            :key="r.id"
            :label="r.desc || `${r.instance_name} (#${r.id})`"
            :value="r.id"
          />
        </el-option-group>
      </el-select>
      <el-date-picker
        v-model="dateRange"
        type="datetimerange"
        range-separator="至"
        start-placeholder="开始时间"
        end-placeholder="结束时间"
        size="default"
        style="width: 380px;"
        :shortcuts="[
          { text: '最近1小时', value: () => { const e = new Date(); return [new Date(e.getTime() - 3600000), e] } },
          { text: '最近6小时', value: () => { const e = new Date(); return [new Date(e.getTime() - 21600000), e] } },
          { text: '最近24小时', value: () => { const e = new Date(); return [new Date(e.getTime() - 86400000), e] } },
        ]"
      />
      <el-button type="primary" :icon="Search" :loading="loading" @click="queryHistory">查询</el-button>
      <el-button :icon="Download" @click="exportCsv">导出 CSV</el-button>
    </div>

    <!-- 查询结果摘要 -->
    <div class="query-result" v-if="totalCount > 0">
      <div class="query-info">
        <span>查询范围：{{ fmtShort(dateRange![0]) }} ~ {{ fmtShort(dateRange![1]) }}</span>
        <span class="divider">|</span>
        <span>数据量：<b>{{ totalPoints.toLocaleString() }}</b> 点</span>
        <span class="divider">|</span>
        <span>实际覆盖：{{ coverageText }}</span>
      </div>
      <el-tag v-if="isCoverageLow" type="warning" size="small" effect="plain">
        数据可能不完整，请检查时间范围或缩小查询区间
      </el-tag>
      <el-tag v-else type="success" size="small" effect="plain">数据完整</el-tag>
    </div>

    <!-- 统计摘要 -->
    <div class="stats-row" v-if="Object.keys(dataMap).length > 0">
      <div v-for="(info, idx) in rollerStats" :key="info.rollerId" class="stat-badge" :style="{ borderColor: colors[idx % colors.length] }">
        <span class="stat-label" :style="{ color: colors[idx % colors.length] }">#{{ info.rollerId }} {{ rollerLookup[info.rollerId]?.desc || rollerLookup[info.rollerId]?.instance_name }}</span>
        <span class="stat-item">最大 <b>{{ info.max.toFixed(2) }}</b></span>
        <span class="stat-item">最小 <b>{{ info.min.toFixed(2) }}</b></span>
        <span class="stat-item">平均 <b>{{ info.avg.toFixed(2) }}</b></span>
        <span class="stat-count" v-if="info.count > 5000">{{ info.count.toLocaleString() }}点→渲染{{ MAX_DISPLAY_POINTS.toLocaleString() }}</span>
        <span class="stat-count" v-else>{{ info.count.toLocaleString() }}点</span>
      </div>
    </div>

    <!-- 图表 -->
    <div class="chart-wrapper" v-loading="loading">
      <div ref="chartRef" class="chart-container"></div>
      <el-empty v-if="!loading && totalCount === 0" description="暂无历史数据，请调整查询条件" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, shallowRef, computed, onMounted, onUnmounted, nextTick, markRaw } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { ArrowLeft, Search, Download } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import * as echarts from 'echarts'
import { getCurrentData, getRollerHistoryBatch } from '@/api/dashboard'
import type { HistoryPoint } from '@/api/dashboard'

const router = useRouter()
const route = useRoute()

// ========== 辊道数据 ==========
interface RollerItem {
  id: number
  seq?: number
  desc?: string
  attr_id: number
  instance_name: string
  current: number
}

const rollerGroups = ref<{ name: string; rollers: RollerItem[] }[]>([])

const rollerLookup = computed(() => {
  const map: Record<number, RollerItem> = {}
  rollerGroups.value.forEach(g => g.rollers.forEach(r => { map[r.id] = r }))
  return map
})

const rollerOptions = computed(() =>
  rollerGroups.value.map(g => ({ groupName: g.name, rollers: g.rollers }))
)

// 组显示名：2150JQ{n} → n#卷取机，其余沿用组名
const groupLabel = (name: string) => {
  const m = /^2150JQ(\d+)$/.exec(name)
  return m ? `${m[1]}#卷取机` : name
}

// 加载辊道列表（用于多选下拉）
const loadRollerList = async () => {
  try {
    const res = await getCurrentData() as any
    if (!res.data) return
    const groupMap: Record<string, RollerItem[]> = {}
    Object.values(res.data).forEach((item: any) => {
      const gn = item.group
      if (!groupMap[gn]) groupMap[gn] = []
      groupMap[gn].push({ id: item.id, seq: item.seq, desc: item.desc, attr_id: item.attr_id, instance_name: item.instance_name, current: item.current })
    })
    rollerGroups.value = Object.entries(groupMap)
      .filter(([name]) => !name.endsWith('Z'))
      .map(([name, rollers]) => ({ name, rollers: rollers.sort((a, b) => (a.seq ?? a.id) - (b.seq ?? b.id)) }))
  } catch (e) {
    console.error('加载辊道列表失败:', e)
  }
}

// ========== 图表状态 ==========
const selectedRollerIds = ref<number[]>([])
const dateRange = ref<[Date, Date] | null>(null)
// 十万级点位对象不做深层响应式，避免被 Proxy 全部代理（内存与渲染开销极大）
const dataMap = shallowRef<Record<string, HistoryPoint[]>>({})
// 查询时一次性预计算的统计与时序边界，避免每次渲染重复遍历全量数据
const statsMap = shallowRef<Record<number, { max: number; min: number; avg: number; count: number }>>({})
const timeBounds = shallowRef<{ min: number; max: number } | null>(null)
const loading = ref(false)
const chartRef = ref<HTMLDivElement>()
let chart: echarts.ECharts | null = null

const colors = [
  '#409eff', '#67c23a', '#e6a23c', '#f56c6c', '#909399',
  '#9b59b6', '#1abc9c', '#e74c3c', '#3498db', '#f39c12',
]

const rollerStats = computed(() =>
  selectedRollerIds.value.map(id => {
    const st = statsMap.value[id]
    if (!st) return { rollerId: id, max: 0, min: 0, avg: 0, count: 0 }
    return { rollerId: id, ...st }
  })
)

const totalCount = computed(() =>
  Object.values(dataMap.value).reduce((s, arr) => s + arr.length, 0)
)

const MAX_DISPLAY_POINTS = 5000

const totalPoints = computed(() =>
  Object.values(dataMap.value).reduce((sum, arr) => sum + arr.length, 0)
)

const querySummaryInfo = computed(() => {
  const bounds = timeBounds.value
  if (totalCount.value === 0 || !dateRange.value || !bounds) return null
  const reqStart = dateRange.value[0].getTime()
  const reqEnd = dateRange.value[1].getTime()
  const reqRange = reqEnd - reqStart
  const actualRange = bounds.max - bounds.min
  const coverage = reqRange > 0 ? Math.min(100, Math.round(actualRange / reqRange * 100)) : 0
  return {
    actualStartMs: bounds.min,
    actualEndMs: bounds.max,
    coverage,
    pointCount: totalPoints.value,
  }
})

const coverageText = computed(() => {
  const info = querySummaryInfo.value
  if (!info) return ''
  const hours = Math.round((info.actualEndMs - info.actualStartMs) / 3600000 * 10) / 10
  return `${fmtShort(new Date(info.actualStartMs))} ~ ${fmtShort(new Date(info.actualEndMs))}（${hours}小时, ${info.coverage}%）`
})

const isCoverageLow = computed(() => {
  const info = querySummaryInfo.value
  return info ? info.coverage < 80 : false
})

const fmtShort = (d: Date | string) => {
  const date = d instanceof Date ? d : new Date(d)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

const fmtFull = (iso: string) => {
  const d = new Date(iso)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

// ========== 查询 ==========
const queryHistory = async () => {
  if (selectedRollerIds.value.length === 0 || !dateRange.value) return
  loading.value = true
  const [start, end] = dateRange.value
  const attrIds = selectedRollerIds.value.map(id => rollerLookup.value[id]?.attr_id).filter(Boolean)

  try {
    const res = await getRollerHistoryBatch(attrIds, start.toISOString(), end.toISOString()) as any
    const raw = res.data || {}
    const map: Record<string, HistoryPoint[]> = {}
    Object.entries(raw).forEach(([key, arr]: [string, any]) => {
      map[key] = (arr || []).sort((a: any, b: any) => new Date(a.recordTime).getTime() - new Date(b.recordTime).getTime())
    })

    // 统计与时序边界一次性算好：十万级数据若放在 computed 中，每次渲染都会全量遍历
    const stats: Record<number, { max: number; min: number; avg: number; count: number }> = {}
    let minTime = Infinity
    let maxTime = -Infinity
    selectedRollerIds.value.forEach(id => {
      const arr = map[String(rollerLookup.value[id]?.attr_id)] || []
      let max = -Infinity, min = Infinity, sum = 0, n = 0
      for (const p of arr) {
        const v = Number(p.currentValue)
        if (!Number.isFinite(v)) continue
        if (v > max) max = v
        if (v < min) min = v
        sum += v
        n++
        const t = new Date(p.recordTime).getTime()
        if (t < minTime) minTime = t
        if (t > maxTime) maxTime = t
      }
      if (n > 0) stats[id] = { max, min, avg: sum / n, count: n }
    })

    dataMap.value = markRaw(map)
    statsMap.value = stats
    timeBounds.value = minTime === Infinity ? null : { min: minTime, max: maxTime }
    await nextTick()
    renderChart()
  } catch (e: any) {
    const msg = e?.message || '未知错误'
    ElMessage.error(`获取历史电流数据失败: ${msg}`)
    dataMap.value = {}
    statsMap.value = {}
    timeBounds.value = null
  } finally {
    loading.value = false
  }
}

// ========== 降采样 ==========
function downsamplePoints(pts: [number, number][], maxPoints: number): [number, number][] {
  if (pts.length <= maxPoints) return pts
  const result: [number, number][] = [pts[0]]
  const bucketSize = (pts.length - 1) / (maxPoints - 1)
  for (let i = 1; i < maxPoints - 1; i++) {
    const start = Math.floor((i - 1) * bucketSize) + 1
    const end = Math.min(Math.floor(i * bucketSize) + 1, pts.length)
    let minVal = Infinity, maxVal = -Infinity
    let minPt = pts[start], maxPt = pts[start]
    for (let j = start; j < end; j++) {
      if (pts[j][1] < minVal) { minVal = pts[j][1]; minPt = pts[j] }
      if (pts[j][1] > maxVal) { maxVal = pts[j][1]; maxPt = pts[j] }
    }
    if (minPt[0] <= maxPt[0]) {
      result.push(minPt)
      if (minPt !== maxPt) result.push(maxPt)
    } else {
      result.push(maxPt)
      if (minPt !== maxPt) result.push(minPt)
    }
  }
  result.push(pts[pts.length - 1])
  return result
}

// ========== 渲染图表 ==========
const renderChart = () => {
  if (!chartRef.value) return
  if (chart) chart.dispose()
  chart = echarts.init(chartRef.value)

  const series: any[] = []
  selectedRollerIds.value.forEach((rollerId, idx) => {
    const roller = rollerLookup.value[rollerId]
    if (!roller) return
    const pts = dataMap.value[String(roller.attr_id)] || []
    if (pts.length === 0) return
    const color = colors[idx % colors.length]
    const rawPts = pts.map(p => [new Date(p.recordTime).getTime(), Number(p.currentValue)] as [number, number])
    const displayPts = downsamplePoints(rawPts, MAX_DISPLAY_POINTS)
    series.push({
      name: `#${rollerId} ${roller.desc || roller.instance_name}`,
      type: 'line',
      smooth: true,
      showSymbol: false,
      sampling: 'lttb',
      lineStyle: { width: 2, color },
      itemStyle: { color },
      areaStyle: series.length === 0 ? {
        color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
          { offset: 0, color: `${color}26` },
          { offset: 1, color: `${color}05` },
        ]),
      } : undefined,
      data: displayPts,
      _rawCount: rawPts.length,
      _displayCount: displayPts.length,
    })
  })

  // 计算实际数据时间范围
  let allMin = Infinity, allMax = -Infinity
  selectedRollerIds.value.forEach(id => {
    const roller = rollerLookup.value[id]
    if (!roller) return
    const pts = dataMap.value[String(roller.attr_id)] || []
    pts.forEach(p => {
      const t = new Date(p.recordTime).getTime()
      if (t < allMin) allMin = t
      if (t > allMax) allMax = t
    })
  })

  chart.setOption({
    tooltip: {
      trigger: 'axis',
      formatter: (params: any) => {
        const t = new Date(params[0].value[0])
        const pad = (n: number) => String(n).padStart(2, '0')
        const timeStr = `${t.getFullYear()}-${pad(t.getMonth() + 1)}-${pad(t.getDate())} ${pad(t.getHours())}:${pad(t.getMinutes())}:${pad(t.getSeconds())}`
        const rows = params.map((p: any) => `${p.marker} ${p.seriesName}: <b>${Number(p.value[1]).toFixed(2)} A</b>`).join('<br/>')
        return `<div style="font-size:12px">${timeStr}<br/>${rows}</div>`
      },
    },
    legend: { data: series.map((s: any) => s.name), top: 0, textStyle: { fontSize: 11 } },
    grid: { left: '6%', right: '3%', top: '10%', bottom: '18%', containLabel: true },
    xAxis: {
      type: 'time',
      min: allMin !== Infinity ? allMin : undefined,
      max: allMax !== -Infinity ? allMax : undefined,
      axisLabel: { color: '#666', fontSize: 10 },
      axisLine: { lineStyle: { color: '#dcdfe6' } },
    },
    yAxis: {
      type: 'value',
      name: '电流 (A)',
      nameTextStyle: { color: '#999', fontSize: 11 },
      axisLabel: { color: '#666', fontSize: 10 },
      splitLine: { lineStyle: { type: 'dashed', color: '#ebeef5' } },
    },
    dataZoom: [
      { type: 'slider', start: 0, end: 100, height: 30, bottom: 4, showDataShadow: true, showDetail: true, filterMode: 'none' },
      { type: 'inside', start: 0, end: 100 },
    ],
    series: [
      ...series,
      {
        name: '预警线',
        type: 'line',
        markLine: {
          silent: true,
          data: [{ yAxis: 6.0, label: { formatter: '预警 6A', color: '#f56c6c', fontSize: 10 }, lineStyle: { color: '#f56c6c', type: 'dashed' } }],
        },
        data: [],
      },
    ],
  })
}

// ========== 导出 CSV ==========
const exportCsv = () => {
  const timeMap: Record<number, Record<number, number>> = {}
  selectedRollerIds.value.forEach(rollerId => {
    const roller = rollerLookup.value[rollerId]
    if (!roller) return
    const pts = dataMap.value[String(roller.attr_id)] || []
    pts.forEach(p => {
      const t = new Date(p.recordTime).getTime()
      if (!timeMap[t]) timeMap[t] = {}
      timeMap[t][rollerId] = Number(p.currentValue)
    })
  })
  const times = Object.keys(timeMap).map(Number).sort((a, b) => a - b)
  const header = ['时间', ...selectedRollerIds.value.map(id => `辊道#${id}`)]
  const rows = times.map(t => {
    const vals = selectedRollerIds.value.map(id => {
      const v = timeMap[t]?.[id]
      return v !== undefined ? v.toFixed(2) : ''
    })
    return [fmtFull(new Date(t).toISOString()), ...vals].join(',')
  })
  const csv = '\uFEFF' + [header.join(','), ...rows].join('\n')
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `辊道电流历史_${new Date().toISOString().slice(0, 10)}.csv`
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  URL.revokeObjectURL(url)
}

// ========== 生命周期 ==========
const handleResize = () => { chart?.resize() }

onMounted(async () => {
  await loadRollerList()

  // 从 query 参数读取默认选中辊道
  const idsParam = route.query.rollerIds as string
  if (idsParam) {
    selectedRollerIds.value = idsParam.split(',').map(Number).filter(n => !isNaN(n))
  }

  // 默认时间范围：当前时间往前 30 分钟
  const now = new Date()
  dateRange.value = [new Date(now.getTime() - 30 * 60 * 1000), now]

  // 如果有选中辊道，自动查询
  if (selectedRollerIds.value.length > 0) {
    await queryHistory()
  }

  window.addEventListener('resize', handleResize)
})

onUnmounted(() => {
  window.removeEventListener('resize', handleResize)
  if (chart) {
    chart.dispose()
    chart = null
  }
})
</script>

<style scoped>
.history-page {
  padding: 0;
}

.page-header {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 16px;
  padding-bottom: 12px;
  border-bottom: 1px solid #ebeef5;
}

.page-title {
  margin: 0;
  font-size: 16px;
  font-weight: bold;
  color: #303133;
}

.toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 14px;
  flex-wrap: wrap;
}

.query-result {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
  padding: 8px 14px;
  background: #f0f9eb;
  border: 1px solid #e1f3d8;
  border-radius: 4px;
  font-size: 12px;
  color: #606266;
}

.query-result:has(.el-tag--warning) {
  background: #fdf6ec;
  border-color: #faecd8;
}

.query-info {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.query-info b {
  color: #303133;
}

.query-info .divider {
  color: #dcdfe6;
}

.stats-row {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}

.stat-badge {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 12px;
  background: #f8f9fa;
  border: 1px solid #e4e7ed;
  border-left: 3px solid;
  border-radius: 4px;
  font-size: 11px;
  color: #606266;
}

.stat-label {
  font-weight: bold;
  font-size: 12px;
  margin-right: 4px;
}

.stat-item {
  color: #909399;
}

.stat-item b {
  color: #303133;
  font-weight: 600;
}

.stat-count {
  color: #c0c4cc;
  font-size: 10px;
  margin-left: 2px;
}

.chart-wrapper {
  min-height: 480px;
}

.chart-container {
  width: 100%;
  height: 520px;
}
</style>
