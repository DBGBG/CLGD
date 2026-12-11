<template>
  <div class="threshold-config">
    <el-card>
      <template #header>
        <div class="page-header">
          <span>高电流阈值配置</span>
          <div class="header-actions">
            <el-button
              type="primary"
              :disabled="!dirtyCount"
              :loading="saving"
              @click="handleSaveDirty"
            >
              保存修改{{ dirtyCount ? ` (${dirtyCount})` : '' }}
            </el-button>
            <el-button @click="openBatchSet">批量设为</el-button>
            <el-button @click="fetchData">刷新</el-button>
          </div>
        </div>
      </template>

      <div class="filter-row">
        <el-radio-group v-model="filterLine" @change="handleFilterChange">
          <el-radio-button value="">全部</el-radio-button>
          <el-radio-button value="ESP">1#ESP</el-radio-button>
          <el-radio-button value="2150">2150</el-radio-button>
        </el-radio-group>
        <el-input
          v-model="keyword"
          placeholder="搜索设备名称 / 点位ID / 工段"
          clearable
          style="margin-left: 16px; width: 280px"
          @keyup.enter="handleFilterChange"
          @clear="handleFilterChange"
        >
          <template #append>
            <el-button :icon="Search" @click="handleFilterChange" />
          </template>
        </el-input>
        <span class="filter-tip">
          修改后点「保存」即时写入数据库；ESP 默认 9.0A / 2150 默认 25.0A
        </span>
      </div>

      <el-table :data="paginatedRows" stripe border v-loading="loading" max-height="560">
        <el-table-column prop="id" label="ID" width="70" sortable />
        <el-table-column prop="instance_name" label="设备名称" min-width="150" show-overflow-tooltip />
        <el-table-column prop="attr_id" label="点位ID" width="120" />
        <el-table-column prop="GDMC" label="工段编码" width="100" />
        <el-table-column prop="line" label="产线" width="80">
          <template #default="{ row }">
            <el-tag :type="row.line === '2150' ? 'warning' : 'primary'" size="small">
              {{ row.line === '2150' ? '2150' : '1#ESP' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="高电流阈值(A)" width="180" fixed="right">
          <template #default="{ row }">
            <el-input-number
              v-model="editMap[row.id]"
              :min="1.0"
              :max="99.0"
              :step="0.5"
              :precision="1"
              size="small"
              controls-position="right"
              style="width: 140px"
            />
          </template>
        </el-table-column>
      </el-table>

      <el-pagination
        class="pagination"
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :page-sizes="[50, 100, 200, 500]"
        layout="total, sizes, prev, pager, next, jumper"
        :total="filteredRows.length"
      />
    </el-card>

    <!-- 批量设值弹层 -->
    <el-dialog v-model="batchVisible" title="批量设置阈值" width="420px">
      <el-form label-width="100px">
        <el-form-item label="目标产线">
          <el-radio-group v-model="batchLine">
            <el-radio value="ESP">1#ESP</el-radio>
            <el-radio value="2150">2150</el-radio>
            <el-radio value="">当前筛选</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="阈值(A)">
          <el-input-number
            v-model="batchValue"
            :min="1.0"
            :max="99.0"
            :step="0.5"
            :precision="1"
            controls-position="right"
          />
        </el-form-item>
      </el-form>
      <div class="batch-tip">
        将影响 {{ batchTargetIds.length }} 个点位
      </div>
      <template #footer>
        <el-button @click="batchVisible = false">取消</el-button>
        <el-button type="primary" :disabled="!batchTargetIds.length" @click="handleBatchApply">
          应用到 {{ batchTargetIds.length }} 个点位
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, watch, onMounted } from 'vue'
import { ElMessage } from 'element-plus'
import { Search } from '@element-plus/icons-vue'
import { getThresholds, updateThresholdsBulk } from '@/api/dashboard'
import type { ThresholdRow } from '@/api/dashboard'

const loading = ref(false)
const saving = ref(false)
const rows = ref<ThresholdRow[]>([])

const filterLine = ref('')
const keyword = ref('')
const page = ref(1)
const pageSize = ref(100)

// 编辑映射：id -> 当前编辑值（初始从后端数据填充）
const editMap = reactive<Record<number, number>>({})

// 计算已修改数量
const dirtyCount = computed(() => {
  let count = 0
  for (const row of rows.value) {
    const original = row.high_threshold ?? 9.0
    const edited = editMap[row.id]
    if (edited !== undefined && edited !== original) count++
  }
  return count
})

// 过滤 + 搜索
const filteredRows = computed(() => {
  let list = rows.value
  if (filterLine.value === '2150') {
    list = list.filter(r => r.line === '2150')
  } else if (filterLine.value === 'ESP') {
    list = list.filter(r => r.line !== '2150')
  }
  const k = keyword.value.trim().toLowerCase()
  if (k) {
    list = list.filter(
      r =>
        r.instance_name.toLowerCase().includes(k) ||
        String(r.attr_id).includes(k) ||
        (r.GDMC || '').toLowerCase().includes(k)
    )
  }
  return list
})

const paginatedRows = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return filteredRows.value.slice(start, start + pageSize.value)
})

const handleFilterChange = () => {
  page.value = 1
}

const extractError = (e: unknown): string => {
  const err = e as { response?: { data?: { message?: string } }; message?: string }
  return err?.response?.data?.message || err?.message || '操作失败'
}

// 加载数据
const fetchData = async () => {
  loading.value = true
  try {
    const res = await getThresholds()
    rows.value = res.data || []
    // 初始化 editMap
    for (const row of rows.value) {
      editMap[row.id] = row.high_threshold ?? (row.line === '2150' ? 25.0 : 9.0)
    }
  } catch (e: unknown) {
    ElMessage.error(`加载失败：${extractError(e)}`)
  } finally {
    loading.value = false
  }
}

// 保存所有已修改行
const handleSaveDirty = async () => {
  const items: { id: number; high_threshold: number }[] = []
  for (const row of rows.value) {
    const original = row.high_threshold ?? 9.0
    const edited = editMap[row.id]
    if (edited !== undefined && edited !== original) {
      items.push({ id: row.id, high_threshold: edited })
    }
  }
  if (!items.length) return
  saving.value = true
  try {
    const res = await updateThresholdsBulk(items)
    const d = res.data
    if (d.failed > 0) {
      ElMessage.warning(`保存完成：成功 ${d.updated}，失败 ${d.failed}`)
      if (d.errors?.length) ElMessage.warning(d.errors[0])
    } else {
      ElMessage.success(`保存成功，已更新 ${d.updated} 个点位阈值`)
    }
    await fetchData()
  } catch (e: unknown) {
    ElMessage.error(`保存失败：${extractError(e)}`)
  } finally {
    saving.value = false
  }
}

// ==================== 批量设值 ====================
const batchVisible = ref(false)
const batchLine = ref<'ESP' | '2150' | ''>('')
const batchValue = ref(9.0)

const batchTargetIds = computed(() => {
  const target = batchLine.value || filterLine.value
  let list = rows.value
  if (target === '2150') list = list.filter(r => r.line === '2150')
  else if (target === 'ESP') list = list.filter(r => r.line !== '2150')
  return list.map(r => r.id)
})

const openBatchSet = () => {
  batchLine.value = (filterLine.value === 'ESP' || filterLine.value === '2150')
    ? filterLine.value as 'ESP' | '2150'
    : ''
  batchValue.value = 9.0
  batchVisible.value = true
}

const handleBatchApply = () => {
  for (const id of batchTargetIds.value) {
    editMap[id] = batchValue.value
  }
  batchVisible.value = false
  ElMessage.success(`已将 ${batchTargetIds.value.length} 个点位设为 ${batchValue.value}A，请点击「保存修改」提交`)
}

// 监听 rows 变化后重建 editMap（刷新时）
watch(rows, (newRows) => {
  for (const row of newRows) {
    editMap[row.id] = row.high_threshold ?? (row.line === '2150' ? 25.0 : 9.0)
  }
})

onMounted(() => {
  fetchData()
})
</script>

<style scoped>
.page-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.header-actions {
  display: flex;
  gap: 8px;
}

.filter-row {
  display: flex;
  align-items: center;
  margin-bottom: 16px;
}

.filter-tip {
  margin-left: 16px;
  font-size: 12px;
  color: #909399;
}

.pagination {
  margin-top: 16px;
  justify-content: flex-end;
}

.batch-tip {
  font-size: 13px;
  color: #606266;
  padding-left: 100px;
}
</style>
