<template>
  <div class="alarm">
    <el-card>
      <template #header>
        <div class="alarm-header">
          <span>报警管理</span>
          <div class="alarm-actions">
            <el-button type="success" @click="handleAcknowledgeAll">全部确认</el-button>
            <el-button type="danger" @click="handleClearAll">清空已确认</el-button>
          </div>
        </div>
      </template>
      <div class="filter-row">
        <el-radio-group v-model="filterLine" @change="handleFilterChange" style="margin-right: 12px">
          <el-radio-button value="">1#ESP</el-radio-button>
          <el-radio-button value="2150">2150</el-radio-button>
        </el-radio-group>
        <el-radio-group v-model="filterStatus" @change="handleFilterChange">
          <el-radio-button value="">全部</el-radio-button>
          <el-radio-button value="unconfirmed">未确认</el-radio-button>
          <el-radio-button value="confirmed">已确认</el-radio-button>
        </el-radio-group>
        <el-date-picker
          v-model="dateRange"
          type="datetimerange"
          range-separator="至"
          start-placeholder="开始时间"
          end-placeholder="结束时间"
          value-format="YYYY-MM-DD HH:mm:ss"
          :shortcuts="dateShortcuts"
          @change="handleFilterChange"
          style="margin-left: 16px; width: 380px"
        />
        <el-button v-if="dateRange" type="primary" link @click="clearDateRange">清除时间</el-button>
      </div>
      <el-table :data="paginatedAlarmData" stripe border v-loading="loading">
        <el-table-column prop="alertTime" label="报警时间" width="180">
          <template #default="{ row }">
            {{ formatDateTime(row.alertTime) }}
          </template>
        </el-table-column>
        <el-table-column prop="startTime" label="告警开始时间" width="180">
          <template #default="{ row }">
            {{ formatDateTime(row.startTime) }}
          </template>
        </el-table-column>
        <el-table-column prop="endTime" label="告警结束时间" width="180">
          <template #default="{ row }">
            {{ formatDateTime(row.endTime) }}
          </template>
        </el-table-column>
        <el-table-column prop="instanceName" label="设备名称" width="150" />
        <el-table-column prop="alertType" label="报警类型" width="120">
          <template #default="{ row }">
            <el-tag :type="getAlertTypeType(row.alertType)">
              {{ row.alertType }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="duration" label="持续时间" width="120">
          <template #default="{ row }">
            {{ row.duration?.toFixed(1) }} 秒
          </template>
        </el-table-column>
        <el-table-column prop="description" label="描述" show-overflow-tooltip />
        <el-table-column prop="status" label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="row.status === 'unconfirmed' ? 'danger' : 'success'">
              {{ row.status === 'unconfirmed' ? '未确认' : '已确认' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="220" fixed="right">
          <template #default="{ row }">
            <el-button
              type="success"
              size="small"
              @click="handleViewChart(row)"
            >
              曲线
            </el-button>
            <el-button
              type="primary"
              size="small"
              :disabled="row.status === 'confirmed'"
              @click="handleAcknowledge(row)"
            >
              确认
            </el-button>
            <el-button type="danger" size="small" @click="handleDelete(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        class="pagination"
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :page-sizes="[10, 20, 50, 100]"
        layout="total, sizes, prev, pager, next, jumper"
        :total="total"
      />
    </el-card>

    <!-- 历史曲线弹层 -->
    <el-dialog
      v-model="chartDialogVisible"
      :title="`电流历史曲线 · ${chartAlarm?.instanceName || ''} · ${chartAlarm?.alertType || ''}`"
      width="900px"
      top="5vh"
      @closed="handleChartClosed"
    >
      <div v-loading="chartLoading" class="chart-wrapper">
        <div ref="chartRef" class="chart-container"></div>
        <el-empty v-if="!chartLoading && chartEmpty" description="该时间段无历史电流数据" />
      </div>
      <div class="chart-info" v-if="chartAlarm">
        <span>报警时间：{{ formatDateTime(chartAlarm.alertTime) }}</span>
        <span>告警区间：{{ formatDateTime(chartAlarm.startTime) }} ~ {{ formatDateTime(chartAlarm.endTime) }}</span>
        <span>持续：{{ chartAlarm.duration?.toFixed(1) }}s</span>
      </div>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted, computed, nextTick } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import axios from 'axios'
import * as echarts from 'echarts'
import { getRollerHistory, getCurrentData } from '@/api/dashboard'

interface AlarmItem {
  id: number
  attrId: number
  instanceName: string
  groupName: string
  alertType: string
  alertTime: string
  startTime: string
  endTime: string
  duration: number
  description: string
  status: string
}

const page = ref(1)
const pageSize = ref(10)
const total = ref(0)
const loading = ref(false)
const filterStatus = ref('')
const filterLine = ref('')
const dateRange = ref<[string, string] | null>(null)

const dateShortcuts = [
  {
    text: '今天',
    value: () => {
      const start = new Date()
      start.setHours(0, 0, 0, 0)
      const end = new Date()
      end.setHours(23, 59, 59, 999)
      return [start, end]
    },
  },
  {
    text: '最近7天',
    value: () => {
      const end = new Date()
      end.setHours(23, 59, 59, 999)
      const start = new Date()
      start.setDate(start.getDate() - 6)
      start.setHours(0, 0, 0, 0)
      return [start, end]
    },
  },
  {
    text: '最近30天',
    value: () => {
      const end = new Date()
      end.setHours(23, 59, 59, 999)
      const start = new Date()
      start.setDate(start.getDate() - 29)
      start.setHours(0, 0, 0, 0)
      return [start, end]
    },
  },
  {
    text: '本月',
    value: () => {
      const now = new Date()
      const start = new Date(now.getFullYear(), now.getMonth(), 1)
      const end = new Date(now.getFullYear(), now.getMonth() + 1, 0, 23, 59, 59, 999)
      return [start, end]
    },
  },
  {
    text: '上月',
    value: () => {
      const now = new Date()
      const start = new Date(now.getFullYear(), now.getMonth() - 1, 1)
      const end = new Date(now.getFullYear(), now.getMonth(), 0, 23, 59, 59, 999)
      return [start, end]
    },
  },
]

const alarmData = ref<AlarmItem[]>([])
let refreshTimer: ReturnType<typeof setInterval> | null = null

// ========== 历史曲线弹层 ==========
const chartDialogVisible = ref(false)
const chartLoading = ref(false)
const chartEmpty = ref(false)
const chartAlarm = ref<AlarmItem | null>(null)
const chartRef = ref<HTMLDivElement>()
let chart: echarts.ECharts | null = null

// 辊道名 → attr_id 映射
const rollerAttrMap = ref<Record<string, number>>({})

const loadRollerAttrMap = async () => {
  try {
    const res = await getCurrentData() as any
    if (!res.data) return
    Object.values(res.data).forEach((item: any) => {
      if (item.instance_name && item.attr_id) {
        rollerAttrMap.value[item.instance_name] = item.attr_id
      }
    })
  } catch (e) {
    console.error('加载辊道映射失败:', e)
  }
}

const handleViewChart = async (row: AlarmItem) => {
  chartAlarm.value = row
  chartDialogVisible.value = true
  chartLoading.value = true
  chartEmpty.value = false

  await nextTick()

  // 查找 attr_id（后端已优先返回真实 attrId；兼容旧数据时回退到名称映射）
  let attrId = row.attrId
  if (!attrId) {
    // 名称映射为异步加载，冷启动时可能尚未就绪，此处兜底再加载一次
    if (Object.keys(rollerAttrMap.value).length === 0) {
      await loadRollerAttrMap()
    }
    attrId = rollerAttrMap.value[row.instanceName]
  }
  if (!attrId) {
    chartLoading.value = false
    chartEmpty.value = true
    return
  }

  // 时间范围：报警时间前后 30 分钟
  const alertTime = new Date(row.alertTime).getTime()
  const startTime = new Date(alertTime - 30 * 60 * 1000).toISOString()
  const endTime = new Date(alertTime + 30 * 60 * 1000).toISOString()

  try {
    const res = await getRollerHistory(attrId, startTime, endTime) as any
    const pts = (res.data || []).sort((a: any, b: any) =>
      new Date(a.recordTime).getTime() - new Date(b.recordTime).getTime()
    )
    if (pts.length === 0) {
      chartEmpty.value = true
      return
    }
    await nextTick()
    renderAlarmChart(pts, row)
  } catch (e) {
    console.error('获取历史曲线失败:', e)
    chartEmpty.value = true
  } finally {
    chartLoading.value = false
  }
}

const renderAlarmChart = (pts: any[], alarm: AlarmItem) => {
  if (!chartRef.value) return
  if (chart) chart.dispose()
  chart = echarts.init(chartRef.value)

  const data = pts.map((p: any) => [new Date(p.recordTime).getTime(), Number(p.currentValue)])
  const alarmStart = alarm.startTime ? new Date(alarm.startTime).getTime() : null
  const alarmEnd = alarm.endTime ? new Date(alarm.endTime).getTime() : null
  const alertTime = new Date(alarm.alertTime).getTime()

  chart.setOption({
    tooltip: {
      trigger: 'axis',
      formatter: (params: any) => {
        const t = new Date(params[0].value[0])
        const pad = (n: number) => String(n).padStart(2, '0')
        const timeStr = `${t.getFullYear()}-${pad(t.getMonth() + 1)}-${pad(t.getDate())} ${pad(t.getHours())}:${pad(t.getMinutes())}:${pad(t.getSeconds())}`
        return `<div style="font-size:12px">${timeStr}<br/>${params[0].marker} 电流: <b>${Number(params[0].value[1]).toFixed(2)} A</b></div>`
      },
    },
    grid: { left: '6%', right: '3%', top: '8%', bottom: '18%', containLabel: true },
    xAxis: {
      type: 'time',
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
      { type: 'slider', start: 0, end: 100, height: 24, bottom: 4 },
      { type: 'inside', start: 0, end: 100 },
    ],
    series: [
      {
        name: alarm.instanceName,
        type: 'line',
        smooth: true,
        showSymbol: false,
        lineStyle: { width: 2, color: '#409eff' },
        itemStyle: { color: '#409eff' },
        areaStyle: {
          color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: '#409eff26' },
            { offset: 1, color: '#409eff05' },
          ]),
        },
        markArea: alarmStart && alarmEnd ? {
          silent: true,
          data: [[
            { xAxis: alarmStart, itemStyle: { color: '#f56c6c55' }, label: { show: true, position: 'top', formatter: '告警区间', color: '#f56c6c', fontSize: 10 } },
            { xAxis: alarmEnd },
          ]],
        } : undefined,
        markLine: {
          silent: true,
          data: [
            { xAxis: alertTime, label: { formatter: '报警时刻', color: '#e6a23c', fontSize: 10 }, lineStyle: { color: '#e6a23c', type: 'solid', width: 2 } },
          ],
        },
        data,
      },
    ],
  })
}

const handleChartClosed = () => {
  if (chart) {
    chart.dispose()
    chart = null
  }
  chartAlarm.value = null
}

const paginatedAlarmData = computed(() => {
  const start = (page.value - 1) * pageSize.value
  const end = start + pageSize.value
  return alarmData.value.slice(start, end)
})

const getAlertTypeType = (type: string) => {
  const map: Record<string, string> = {
    '严重跳闸报警': 'danger',
    '跳闸报警': 'warning',
    '卡阻报警': 'info',
  }
  return map[type] || 'info'
}

// 格式化日期时间
const formatDateTime = (dateTime: string | Date | null) => {
  if (!dateTime) return '-'
  const date = new Date(dateTime)
  if (isNaN(date.getTime())) return '-'
  const year = date.getFullYear()
  const month = String(date.getMonth() + 1).padStart(2, '0')
  const day = String(date.getDate()).padStart(2, '0')
  const hours = String(date.getHours()).padStart(2, '0')
  const minutes = String(date.getMinutes()).padStart(2, '0')
  const seconds = String(date.getSeconds()).padStart(2, '0')
  return `${year}-${month}-${day} ${hours}:${minutes}:${seconds}`
}

// 获取报警数据
const fetchAlarms = async (silent = false) => {
  if (!silent) loading.value = true
  try {
    const params: Record<string, string> = {}
    if (filterLine.value) {
      params.line = filterLine.value
    }
    if (filterStatus.value) {
      params.status = filterStatus.value
    }
    if (dateRange.value) {
      params.startTime = dateRange.value[0]
      params.endTime = dateRange.value[1]
    }
    const response = await axios.get('/api/alarms', { params })
    if (response.data.code === 0) {
      alarmData.value = (response.data.data || []).map((item: any) => ({
        id: item.id,
        attrId: item.attrId,
        instanceName: item.instanceName,
        groupName: item.groupName,
        alertType: item.alertType,
        alertTime: item.alertTime,
        startTime: item.startTime,
        endTime: item.endTime,
        duration: item.duration,
        description: item.description,
        status: item.status || 'unconfirmed',
      }))
      total.value = alarmData.value.length
    }
  } catch (error) {
    console.error('获取报警数据失败:', error)
    ElMessage.error('获取报警数据失败')
  } finally {
    loading.value = false
  }
}

// 筛选状态变化
const handleFilterChange = () => {
  page.value = 1
  fetchAlarms()
}

const clearDateRange = () => {
  dateRange.value = null
  handleFilterChange()
}

// 确认单条报警
const handleAcknowledge = async (row: AlarmItem) => {
  try {
    await ElMessageBox.confirm(
      `确认已处理该报警 [${row.instanceName} - ${row.alertType}]？`,
      '确认报警',
      { confirmButtonText: '确认', cancelButtonText: '取消', type: 'warning' }
    )
    await axios.post(`/api/alarms/${row.id}/acknowledge`, { line: filterLine.value || undefined })
    ElMessage.success('报警已确认')
    // 刷新列表
    await fetchAlarms()
  } catch (error: any) {
    if (error !== 'cancel') {
      console.error('确认报警失败:', error)
      ElMessage.error('确认报警失败')
    }
  }
}

// 确认全部报警
const handleAcknowledgeAll = async () => {
  if (alarmData.value.length === 0) {
    ElMessage.warning('当前没有未确认的报警')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确认处理全部 ${alarmData.value.length} 条报警？`,
      '全部确认',
      { confirmButtonText: '确认', cancelButtonText: '取消', type: 'warning' }
    )
    await axios.post('/api/alarms/acknowledge-all', { line: filterLine.value || undefined })
    ElMessage.success('全部报警已确认')
    // 刷新列表
    await fetchAlarms()
  } catch (error: any) {
    if (error !== 'cancel') {
      console.error('全部确认失败:', error)
      ElMessage.error('全部确认失败')
    }
  }
}

// 删除报警（调用后端API）
const handleDelete = async (row: AlarmItem) => {
  try {
    await ElMessageBox.confirm(
      `确定删除该报警记录 [${row.instanceName}]？`,
      '删除确认',
      { confirmButtonText: '删除', cancelButtonText: '取消', type: 'error' }
    )
    await axios.delete(`/api/alarms/${row.id}`, { params: { line: filterLine.value || undefined } })
    ElMessage.success('报警已删除')
    // 刷新列表
    await fetchAlarms()
  } catch (error: any) {
    if (error !== 'cancel') {
      console.error('删除报警失败:', error)
      ElMessage.error('删除报警失败')
    }
  }
}

// 清空已确认的报警（调用后端API）
const handleClearAll = async () => {
  const confirmedCount = alarmData.value.filter((item) => item.status === 'confirmed').length
  if (confirmedCount === 0) {
    ElMessage.warning('没有已确认的报警需要清空')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确定清空全部 ${confirmedCount} 条已确认的报警？`,
      '清空确认',
      { confirmButtonText: '清空', cancelButtonText: '取消', type: 'warning' }
    )
    await axios.delete('/api/alarms/clear-confirmed', { params: { line: filterLine.value || undefined } })
    ElMessage.success(`已清空 ${confirmedCount} 条已确认的报警`)
    // 刷新列表
    await fetchAlarms()
  } catch (error: any) {
    if (error !== 'cancel') {
      console.error('清空已确认报警失败:', error)
      ElMessage.error('清空已确认报警失败')
    }
  }
}

onMounted(() => {
  fetchAlarms()
  loadRollerAttrMap()
  // 定时刷新数据（每 5 秒）
  refreshTimer = setInterval(() => {
    fetchAlarms(true)
  }, 5000)
})
onUnmounted(() => {
  // 清除定时器
  if (refreshTimer) {
    clearInterval(refreshTimer)
    refreshTimer = null
  }
  // 销毁图表
  if (chart) {
    chart.dispose()
    chart = null
  }
  window.removeEventListener('resize', handleResize)
})

const handleResize = () => { chart?.resize() }
window.addEventListener('resize', handleResize)
</script>

<style scoped>
.alarm-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.alarm-actions {
  display: flex;
  gap: 12px;
}

.filter-row {
  margin-bottom: 16px;
}

.pagination {
  margin-top: 20px;
  justify-content: flex-end;
}

.chart-wrapper {
  min-height: 360px;
}

.chart-container {
  width: 100%;
  height: 380px;
}

.chart-info {
  display: flex;
  gap: 16px;
  flex-wrap: wrap;
  padding: 10px 0 4px;
  border-top: 1px solid #eee;
  margin-top: 12px;
  font-size: 12px;
  color: #888;
}
</style>
