<template>
  <div class="ledger">
    <el-card>
      <template #header>
        <div class="ledger-header">
          <span>设备台账维护（设备名称 ↔ 点位ID）</span>
          <div class="ledger-actions">
            <el-button type="success" @click="openImport">批量导入</el-button>
            <el-button type="primary" @click="handleCreate">新增点位</el-button>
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
          placeholder="搜索设备名称 / 点位ID / 工段 / 描述"
          clearable
          style="margin-left: 16px; width: 320px"
          @keyup.enter="handleFilterChange"
          @clear="handleFilterChange"
        >
          <template #append>
            <el-button :icon="Search" @click="handleFilterChange" />
          </template>
        </el-input>
        <span class="filter-tip">修改后实时生效于主控界面电流监测；检测引擎台账不受本页影响</span>
      </div>
      <el-table :data="paginatedRows" stripe border v-loading="loading" max-height="560">
        <el-table-column prop="id" label="ID" width="80" sortable />
        <el-table-column prop="instance_name" label="设备名称" min-width="160" show-overflow-tooltip />
        <el-table-column prop="attr_id" label="点位ID" width="130" />
        <el-table-column prop="GDMC" label="工段编码" width="110" />
        <el-table-column prop="line" label="产线" width="90">
          <template #default="{ row }">
            <el-tag :type="row.line === '2150' ? 'warning' : 'primary'" size="small">
              {{ row.line === '2150' ? '2150' : '1#ESP' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="desc" label="点位描述" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">
            {{ row.desc || '-' }}
          </template>
        </el-table-column>
        <el-table-column prop="updated_at" label="更新时间" width="170">
          <template #default="{ row }">
            {{ formatDateTime(row.updated_at) }}
          </template>
        </el-table-column>
        <el-table-column label="操作" width="140" fixed="right">
          <template #default="{ row }">
            <el-button type="primary" size="small" @click="handleEdit(row)">编辑</el-button>
            <el-button type="danger" size="small" @click="handleDelete(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        class="pagination"
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :page-sizes="[20, 50, 100, 200, 500]"
        layout="total, sizes, prev, pager, next, jumper"
        :total="filteredRows.length"
      />
    </el-card>

    <!-- 新增/编辑弹层 -->
    <el-dialog
      v-model="dialogVisible"
      :title="editingId === null ? '新增台账点位' : `编辑台账 · ID ${editingId}`"
      width="480px"
    >
      <el-form ref="formRef" :model="form" :rules="formRules" label-width="100px">
        <el-form-item label="设备名称" prop="instance_name">
          <el-input v-model="form.instance_name" placeholder="如 R2150G1-1M1 / LcRt25" />
        </el-form-item>
        <el-form-item label="点位ID" prop="attr_id">
          <el-input v-model="form.attr_id" placeholder="纯数字 attr_id，如 131308173" />
        </el-form-item>
        <el-form-item label="工段编码" prop="GDMC">
          <el-input v-model="form.GDMC" placeholder="如 2150G1 / 1ESP1 / 1ESP1ZS" />
        </el-form-item>
        <el-form-item label="点位描述" prop="description">
          <el-input
            v-model="form.description"
            type="textarea"
            :rows="2"
            maxlength="255"
            show-word-limit
            placeholder="选填，如：2150钢带生产线-层冷辊道1-1电机2电流"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="handleSave">保存</el-button>
      </template>
    </el-dialog>

    <!-- 批量导入弹层 -->
    <el-dialog v-model="importVisible" title="批量导入点位" width="680px">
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
        placeholder="直接粘贴 Excel 列或输入 CSV，每行四列：设备名称、点位ID、工段编码、点位描述（描述可省）。支持制表符/逗号分隔，首行表头自动跳过。&#10;例：R2150G1-1M1&#9;132668418&#9;2150G1&#9;2150钢带生产线-层冷辊道1-1电机1电流"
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
import { ElMessage, ElMessageBox } from 'element-plus'
import { Search } from '@element-plus/icons-vue'
import type { FormInstance, FormRules } from 'element-plus'
import { getLedger, createLedger, updateLedger, deleteLedger, importLedger } from '@/api/dashboard'
import type { LedgerRow, LedgerPayload } from '@/api/dashboard'

const loading = ref(false)
const saving = ref(false)
const rows = ref<LedgerRow[]>([])

const filterLine = ref('')
const keyword = ref('')
const page = ref(1)
const pageSize = ref(50)

// 全量拉取后前端过滤+分页（台账仅数百行），避免每次筛选都请求接口
// 描述列也参与关键字搜索
const filteredRows = computed(() => {
  let list = rows.value
  if (filterLine.value) {
    list = list.filter(r => (filterLine.value === '2150' ? r.line === '2150' : r.line !== '2150'))
  }
  const k = keyword.value.trim().toLowerCase()
  if (k) {
    list = list.filter(
      r =>
        r.instance_name.toLowerCase().includes(k) ||
        String(r.attr_id).includes(k) ||
        (r.GDMC || '').toLowerCase().includes(k) ||
        (r.desc || '').toLowerCase().includes(k)
    )
  }
  return list
})

const paginatedRows = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return filteredRows.value.slice(start, start + pageSize.value)
})

// 提取后端错误信息（业务码非 0 时拦截器抛 Error，HTTP 错误在 response.data.message）
const extractError = (e: any): string => {
  return e?.response?.data?.message || e?.message || '操作失败'
}

const fetchData = async () => {
  loading.value = true
  try {
    const res = await getLedger()
    rows.value = res.data || []
  } catch (e: any) {
    ElMessage.error(`台账加载失败：${extractError(e)}`)
  } finally {
    loading.value = false
  }
}

const handleFilterChange = () => {
  page.value = 1
}

const formatDateTime = (val: string | null): string => {
  if (!val) return '-'
  const d = new Date(val)
  if (isNaN(d.getTime())) return val
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

// ==================== 新增/编辑 ====================

const dialogVisible = ref(false)
const editingId = ref<number | null>(null)
const formRef = ref<FormInstance>()
const form = reactive({ instance_name: '', attr_id: '', GDMC: '', description: '' })

const formRules: FormRules = {
  instance_name: [
    { required: true, message: '请输入设备名称', trigger: 'blur' },
    { max: 64, message: '不超过 64 字符', trigger: 'blur' },
  ],
  attr_id: [
    { required: true, message: '请输入点位ID', trigger: 'blur' },
    { pattern: /^\d+$/, message: '点位ID必须为纯数字', trigger: 'blur' },
  ],
  GDMC: [
    { required: true, message: '请输入工段编码', trigger: 'blur' },
    { max: 32, message: '不超过 32 字符', trigger: 'blur' },
  ],
  description: [{ max: 255, message: '不超过 255 字符', trigger: 'blur' }],
}

const handleCreate = () => {
  editingId.value = null
  form.instance_name = ''
  form.attr_id = ''
  form.GDMC = ''
  form.description = ''
  dialogVisible.value = true
}

const handleEdit = (row: LedgerRow) => {
  editingId.value = row.id
  form.instance_name = row.instance_name
  form.attr_id = String(row.attr_id)
  form.GDMC = row.GDMC
  form.description = row.desc || ''
  dialogVisible.value = true
}

const handleSave = async () => {
  if (!formRef.value) return
  await formRef.value.validate(async (valid) => {
    if (!valid) return
    saving.value = true
    try {
      if (editingId.value === null) {
        await createLedger({ ...form })
        ElMessage.success('新增成功')
      } else {
        await updateLedger(editingId.value, { ...form })
        ElMessage.success('修改成功，界面数据已同步刷新')
      }
      dialogVisible.value = false
      await fetchData()
    } catch (e: any) {
      ElMessage.error(`保存失败：${extractError(e)}`)
    } finally {
      saving.value = false
    }
  })
}

const handleDelete = async (row: LedgerRow) => {
  try {
    await ElMessageBox.confirm(
      `确认删除台账「${row.instance_name}」（点位ID ${row.attr_id}）？删除后该点位将从电流监测中消失`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
  } catch {
    return
  }
  try {
    await deleteLedger(row.id)
    ElMessage.success('删除成功')
    await fetchData()
  } catch (e: any) {
    ElMessage.error(`删除失败：${extractError(e)}`)
  }
}

// ==================== 批量导入 ====================

const importVisible = ref(false)
const importing = ref(false)
const importMode = ref<'skip' | 'overwrite'>('skip')
const importText = ref('')
const fileInputRef = ref<HTMLInputElement>()

// 解析粘贴/文件文本：制表符或逗号分隔，列序=设备名称/点位ID/工段/描述（可省），首行表头自动跳过
const importParsed = computed(() => {
  const rows: LedgerPayload[] = []
  const errors: string[] = []
  const lines = importText.value.split(/\r?\n/).map(l => l.trim()).filter(l => l)
  lines.forEach((line, idx) => {
    const cells = (line.includes('\t') ? line.split('\t') : line.split(',')).map(c => c.trim())
    if (idx === 0 && /设备名称|instance_name/i.test(cells[0])) return
    const [instance_name, attr_id, gdmc, description] = cells
    if (!instance_name || !/^\d+$/.test(attr_id || '') || !gdmc) {
      errors.push(`第 ${idx + 1} 行格式不符（需：设备名称、纯数字点位ID、工段编码）：${line.slice(0, 60)}`)
      return
    }
    rows.push({ instance_name, attr_id, GDMC: gdmc, description: description || '' })
  })
  return { rows, errors }
})

const openImport = () => {
  importText.value = ''
  importMode.value = 'skip'
  importVisible.value = true
}

const handleFile = (e: Event) => {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  const reader = new FileReader()
  reader.onload = () => {
    importText.value = String(reader.result || '').replace(/^\uFEFF/, '')
  }
  reader.readAsText(file, 'utf-8')
  input.value = ''
}

const handleImport = async () => {
  if (!importParsed.value.rows.length) return
  importing.value = true
  try {
    const res = await importLedger(importParsed.value.rows, importMode.value)
    const d = res.data
    ElMessage.success(`导入完成：新增 ${d.inserted}、覆盖 ${d.updated}、跳过 ${d.skipped}${d.failed ? `、失败 ${d.failed}` : ''}`)
    if (d.errors?.length) {
      ElMessage.warning(d.errors[0])
    }
    importVisible.value = false
    await fetchData()
  } catch (e: any) {
    ElMessage.error(`导入失败：${extractError(e)}`)
  } finally {
    importing.value = false
  }
}

onMounted(() => {
  fetchData()
})
</script>

<style scoped>
.ledger-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.ledger-actions {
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

.import-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 12px;
}

.import-preview {
  margin-top: 12px;
}

.import-errors {
  margin-top: 8px;
  max-height: 120px;
  overflow-y: auto;
  font-size: 12px;
  color: #f56c6c;
  line-height: 1.6;
}
</style>
