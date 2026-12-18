import express from 'express'
import cors from 'cors'
import fs from 'fs'
import path from 'path'
import { fileURLToPath } from 'url'
import { spawn } from 'child_process'
import mysql from 'mysql2/promise'

const __filename = fileURLToPath(import.meta.url)
const __dirname = path.dirname(__filename)

const app = express()
app.use(cors())
app.use(express.json())

// 缓存配置（避免每次请求都重新获取外部 API 数据）
let currentDataCache = null
let currentDataCacheTime = 0
const CACHE_TTL_MS = 30 * 1000 // 缓存 30 秒

let speedDataCache = null
let speedDataCacheTime = 0

// 外部 API 配置（单个点位最新数据）
const API_URL_BATCH = 'https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exRedisManage/recentVal/batch?appKey=240622160158015900001'
// 外部 API 配置（历史点位数据，支持短时间窗查询，500ms 粒度）
const API_URL_QUERY_ATTRS = 'https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/queryByAttrIds?appKey=240622160158015900001'

// MySQL 数据库配置
const DB_CONFIG = {
  host: '10.51.190.70',
  port: 3306,
  user: 'test',
  password: '1234',
  database: 'laminar_rt_db',
  charset: 'utf8mb4',
}

// 创建数据库连接池
const pool = mysql.createPool({
  ...DB_CONFIG,
  waitForConnections: true,
  connectionLimit: 10,
  queueLimit: 0,
})

// 初始化数据库表结构（添加 status 字段）
async function initDatabase() {
  try {
    const connection = await pool.getConnection()
    try {
      // 检查 roller_alerts 表是否存在 status 字段
      const [columns] = await connection.execute(
        `SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS 
         WHERE TABLE_SCHEMA = ? AND TABLE_NAME = 'roller_alerts' AND COLUMN_NAME = 'status'`,
        [DB_CONFIG.database]
      )
      if (columns.length === 0) {
        await connection.execute(`ALTER TABLE roller_alerts ADD COLUMN status VARCHAR(20) DEFAULT 'unconfirmed'`)
        await connection.execute(`UPDATE roller_alerts SET status = 'unconfirmed' WHERE status IS NULL`)
        console.log('[INFO] 已给 roller_alerts 表添加 status 字段')
      }

      // 设备台账表：设备名称与点位 attr_id 的唯一数据源（不再读 CSV 台账），由界面「设备台账」页维护
      await connection.execute(`CREATE TABLE IF NOT EXISTS meter_ledger (
        id INT PRIMARY KEY COMMENT '台账ID',
        instance_name VARCHAR(64) NOT NULL COMMENT '设备名称',
        attr_id VARCHAR(32) NOT NULL COMMENT '点位属性ID',
        GDMC VARCHAR(32) NOT NULL COMMENT '工段编码',
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
        INDEX idx_ledger_gdmc (GDMC)
      ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='设备名称与点位属性ID台账'`)
      // description 列：点位描述同样入库；首次加列时从 point_desc_2150.json 一次性播种存量描述
      const [descCols] = await connection.execute(
        `SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS 
         WHERE TABLE_SCHEMA = ? AND TABLE_NAME = 'meter_ledger' AND COLUMN_NAME = 'description'`,
        [DB_CONFIG.database]
      )
      if (descCols.length === 0) {
        await connection.execute(`ALTER TABLE meter_ledger ADD COLUMN description VARCHAR(255) NULL COMMENT '点位描述' AFTER GDMC`)
        let seed = {}
        try {
          seed = JSON.parse(fs.readFileSync(path.join(__dirname, 'point_desc_2150.json'), 'utf-8'))
        } catch (e) {
          console.error('[警告] point_desc_2150.json 不可读，跳过描述播种:', e.message)
        }
        let seeded = 0
        for (const [attrId, desc] of Object.entries(seed)) {
          const [res] = await connection.execute('UPDATE meter_ledger SET description = ? WHERE attr_id = ?', [String(desc), attrId])
          seeded += res.affectedRows
        }
        console.log(`[INFO] meter_ledger 已添加 description 列，并从 JSON 播种 ${seeded} 条点位描述`)
      }
      // high_threshold 列：每点位独立高电流阈值(A)，ESP 默认 9.0，2150 默认 25.0
      const [htCols] = await connection.execute(
        `SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
         WHERE TABLE_SCHEMA = ? AND TABLE_NAME = 'meter_ledger' AND COLUMN_NAME = 'high_threshold'`,
        [DB_CONFIG.database]
      )
      if (htCols.length === 0) {
        await connection.execute(`ALTER TABLE meter_ledger ADD COLUMN high_threshold DECIMAL(6,2) NULL COMMENT '高电流阈值(A)' AFTER description`)
        await connection.execute(`UPDATE meter_ledger SET high_threshold = 9.0 WHERE GDMC LIKE '1ESP%'`)
        await connection.execute(`UPDATE meter_ledger SET high_threshold = 25.0 WHERE GDMC LIKE '2150%'`)
        console.log('[INFO] meter_ledger 已添加 high_threshold 列，ESP=9.0A / 2150=25.0A')
      }

      const [cntRows] = await connection.execute('SELECT COUNT(*) as count FROM meter_ledger')
      if (cntRows[0].count === 0) {
        console.error('[警告] meter_ledger 表为空，电流监测将无点位可展示，请在「设备台账」页导入或录入数据')
      }

      // 辊道状态编码映射表：EHM 的 line+grp+seq ↔ 台账 instance_name/attr_id，支持人工校正
      await connection.execute(`CREATE TABLE IF NOT EXISTS roller_status_map (
        id INT AUTO_INCREMENT PRIMARY KEY,
        line VARCHAR(16) NOT NULL COMMENT '产线(1#ESP/2150等)',
        grp VARCHAR(8) NOT NULL COMMENT '组(G1/G2等)',
        seq INT NOT NULL COMMENT '辊道序号',
        instance_name VARCHAR(64) NULL COMMENT '台账设备名(如 LcRt25)',
        attr_id VARCHAR(32) NULL COMMENT '电流点位attr_id',
        roll_code VARCHAR(64) NULL COMMENT '辊道编码覆盖(空则用EHM值)',
        motor_code VARCHAR(64) NULL COMMENT '电机编码覆盖(空则用EHM值)',
        description VARCHAR(255) NULL COMMENT '备注描述',
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
        UNIQUE KEY uk_line_grp_seq (line, grp, seq)
      ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='辊道状态编码↔台账点位映射(人工维护)'`)
      // 启动时补齐映射（INSERT IGNORE 不覆盖人工编辑，只补充缺失项）
      {
        const [led] = await connection.execute(
          "SELECT instance_name, attr_id FROM meter_ledger WHERE GDMC LIKE '1ESP%' OR GDMC LIKE '2150%'")
        const groupOrder = Object.keys(GROUP_SIZES)
        let seeded = 0
        for (const item of led) {
          const name = item.instance_name || ''
          let key = null
          const m = name.match(/^LcRt(\d+)$/i)
          if (m) {
            const idx = parseInt(m[1])
            let offset = 0
            for (const grp of groupOrder) {
              const size = GROUP_SIZES[grp]
              if (idx <= offset + size) { key = ['1#ESP', grp, idx]; break }
              offset += size
            }
          } else {
            const m2 = name.match(/^R2150G(\d+)-(\d+)M\d+$/)
            if (m2) key = ['2150', `G${m2[1]}`, parseInt(m2[2])]
          }
          if (!key) continue
          const [ir] = await connection.execute(
            'INSERT IGNORE INTO roller_status_map (line, grp, seq, instance_name, attr_id) VALUES (?, ?, ?, ?, ?)',
            [key[0], key[1], key[2], key[0] === '2150' ? `R2150G${key[1].slice(1)}-${key[2]}` : name, item.attr_id || null]
          )
          seeded += ir.affectedRows
        }
        if (seeded) console.log(`[INFO] roller_status_map 补齐播种 ${seeded} 条台账↔EHM编码映射`)
      }
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('[警告] 初始化数据库失败:', error.message)
  }
}

// 台账缓存：唯一数据源为数据库 meter_ledger 表；DB 异常时直接报错，不回退 CSV
let rollerData = null
async function getRollerData() {
  if (rollerData) return rollerData
  const connection = await pool.getConnection()
  try {
    const [rows] = await connection.execute('SELECT id, instance_name, attr_id, GDMC, description, high_threshold FROM meter_ledger ORDER BY id')
    rollerData = rows.map(r => ({
      id: String(r.id),
      instance_name: r.instance_name,
      attr_id: String(r.attr_id),
      GDMC: r.GDMC,
      description: r.description || '',
      high_threshold: r.high_threshold != null ? parseFloat(r.high_threshold) : null,
    }))
    return rollerData
  } finally {
    connection.release()
  }
}

// 启动时初始化数据库
initDatabase()

// 台账增删改后失效台账/电流/转速缓存，下一次请求自动重载新数据
function invalidateLedgerCache() {
  rollerData = null
  currentDataCache = null
  currentDataCacheTime = 0
  speedDataCache = null
  speedDataCacheTime = 0
}

// 产线过滤：line=2150 → GDMC 以 2150 开头；line=ESP/1#ESP → 其余（1ESP*）；不传 → 全部
// 2#~5#ESP 电流点位未接入台账，由 EHM 占位逻辑单独处理（isEhmPlaceholderLine）
function matchLine(item, line) {
  if (!line) return true
  const is2150 = (item.GDMC || '').startsWith('2150')
  return line === '2150' ? is2150 : !is2150
}

// 电流点位未接入、辊道结构来自 EHM 台账的产线（2#~5#ESP）
const EHM_PLACEHOLDER_LINES = ['2#ESP', '3#ESP', '4#ESP', '5#ESP']
function isEhmPlaceholderLine(line) {
  return EHM_PLACEHOLDER_LINES.includes(line)
}

// EHM 占位辊道合成 id（台账 id ≤ 683，合成 id 从 10000 起避免冲突）
function ehmRollerId(line, grp, seq) {
  const n = parseInt(line) || 0
  const g = parseInt(String(grp).slice(1)) || 0
  return 10000 + n * 1000 + g * 100 + seq
}

// 从 EHM 台账生成占位辊道（电流显示 -，结构/数量与辊道状态页一致）
async function getEhmPlaceholderRollers(line) {
  const data = await getEhmData()
  return (data.rows || [])
    .filter(r => (r.line || DEFAULT_LINE) === line)
    .map(r => ({
      id: ehmRollerId(line, r.grp, r.seq),
      seq: r.seq,
      instance_name: `R${parseInt(line)}ESP${r.grp}-${r.seq}`,
      attr_id: NaN,
      group: `${parseInt(line)}ESP${String(r.grp).slice(1)}`,
    }))
}

// 2150 真实点位：每个点位一张卡片，电流显示原始值（不做聚合计算）
// 层冷卡片编号 = 电机号（组内唯一）；卷取机卡片编号 = 组内顺序号（按台账行序）
function seq2150(item, counters) {
  const m = /^R2150G\d+-\d+M(\d+)$/.exec(item.instance_name || '')
  if (m) return Number(m[1])
  const gn = item.GDMC || ''
  counters[gn] = (counters[gn] || 0) + 1
  return counters[gn]
}

// 按工段分组获取辊道信息
async function getRollersByGroup(line) {
  if (isEhmPlaceholderLine(line)) {
    const groups = {}
    for (const r of await getEhmPlaceholderRollers(line)) {
      if (!groups[r.group]) groups[r.group] = []
      groups[r.group].push(r)
    }
    return groups
  }
  const data = await getRollerData()
  const groups = {}
  const seqCounters = {}
  
  data.forEach(item => {
    if (!matchLine(item, line)) {
      return
    }
    const groupName = item.GDMC || '其他'
    // 过滤掉 ZS 组（转速点位，GDMC 包含 ZS）
    if (groupName.includes('ZS')) {
      return
    }
    if (!groups[groupName]) {
      groups[groupName] = []
    }
    const is2150 = groupName.startsWith('2150')
    // 描述来自数据库 description 列；2150 无描述时降级为设备名
    const desc = item.description || (is2150 ? item.instance_name : '')
    groups[groupName].push({
      id: parseInt(item.id),
      ...(is2150 ? { seq: seq2150(item, seqCounters) } : {}),
      ...(desc ? { desc } : {}),
      instance_name: item.instance_name,
      attr_id: parseInt(item.attr_id),
      group: groupName,
      high_threshold: item.high_threshold || null,
    })
  })
  for (const rs of Object.values(groups)) {
    rs.sort((a, b) => (a.seq ?? a.id) - (b.seq ?? b.id))
  }
  
  return groups
}

// 获取单个点位的最新数据（备用）
async function fetchSinglePointData(attrId) {
  try {
    const response = await fetch(API_URL_BATCH.replace('batch', 'single'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ attrId }),
    })
    if (!response.ok) return null
    const result = await response.json()
    if (result.code !== '0' && result.code !== 0) return null
    const data = result.data
    if (data && data.value !== null && data.value !== undefined) return parseFloat(data.value)
    return null
  } catch (error) {
    return null
  }
}

// 从外部 API 批量获取实时电流数据（单次上限 210 点，超出自动分批）
const CURRENT_BATCH_LIMIT = 210
async function fetchCurrentDataFromApi() {
  // 检查缓存是否有效
  const now = Date.now()
  if (currentDataCache && (now - currentDataCacheTime) < CACHE_TTL_MS) {
    console.log(`[INFO] 使用缓存的电流数据，缓存时间: ${new Date(currentDataCacheTime).toLocaleString()}`)
    return currentDataCache
  }
  
  const data = await getRollerData()
  const validItems = data.filter(item => !(item.GDMC && item.GDMC.includes('ZS')))
  const attrIds = validItems.map(item => parseInt(item.attr_id)).filter(Boolean)
  
  console.log(`[INFO] 正在从外部 API 批量获取 ${attrIds.length} 个点位的最新电流数据...`)
  
  const currentMap = {}
  // 分批请求（API 单次上限 210 点），任一批失败不影响其他批
  for (let i = 0; i < attrIds.length; i += CURRENT_BATCH_LIMIT) {
    const batchIds = attrIds.slice(i, i + CURRENT_BATCH_LIMIT)
    try {
      const response = await fetch(API_URL_BATCH, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ attrId: batchIds }),
      })
      
      if (!response.ok) {
        console.error(`[ERROR] 批量电流API请求失败: ${response.status}（批 ${i / CURRENT_BATCH_LIMIT + 1}）`)
        continue
      }
      const result = await response.json()
      if (String(result.code) === '0') {
        const batchData = result.data || {}
        for (const [attrIdStr, pointData] of Object.entries(batchData)) {
          if (pointData && pointData.value !== null && pointData.value !== undefined) {
            currentMap[attrIdStr] = parseFloat(pointData.value)
          }
        }
      } else {
        console.error(`[ERROR] 批量电流API错误: ${result.message}（批 ${i / CURRENT_BATCH_LIMIT + 1}）`)
      }
    } catch (e) {
      console.error(`[ERROR] 批量电流API异常: ${e.message}（批 ${i / CURRENT_BATCH_LIMIT + 1}）`)
    }
  }
  
  console.log(`[INFO] API 数据获取成功，共 ${Object.keys(currentMap).length} 条`)
  const result = { currentMap, timestamp: new Date().toISOString() }
  
  currentDataCache = result
  currentDataCacheTime = now
  
  return result
}

// ==================== 实时轮询（短窗 queryByAttrIds → 内存快照） ====================
// 默认每 1000ms 轮询一次；环境变量 REALTIME_POLL_MS=0 可关闭并退回 recentVal/batch + 30s 缓存。
const REALTIME_POLL_MS = Math.max(0, Number(process.env.REALTIME_POLL_MS ?? 1000))
const REALTIME_WINDOW_SEC = Math.max(1, Number(process.env.REALTIME_WINDOW_SEC || 3))
const QUERY_BATCH_LIMIT = 210

let realtimeSnapshot = null
let realtimePolling = false
const realtimeStats = {
  enabled: REALTIME_POLL_MS > 0,
  pollMs: REALTIME_POLL_MS,
  windowSec: REALTIME_WINDOW_SEC,
  seq: 0,
  lastPollMs: null,
  lastError: null,
  lastDataTs: null,
  pointCount: 0,
}

async function pollRealtimeOnce() {
  const t0 = Date.now()
  const data = await getRollerData()
  const attrIds = data
    .filter(item => !(item.GDMC && item.GDMC.includes('ZS')))
    .map(item => parseInt(item.attr_id))
    .filter(Boolean)
  const endMs = Date.now()
  const startMs = endMs - REALTIME_WINDOW_SEC * 1000
  const batches = []
  for (let i = 0; i < attrIds.length; i += QUERY_BATCH_LIMIT) {
    batches.push(attrIds.slice(i, i + QUERY_BATCH_LIMIT))
  }
  const results = await Promise.all(batches.map(async (batch) => {
    const resp = await fetch(API_URL_QUERY_ATTRS, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        map: Object.fromEntries(batch.map(id => [String(id), null])),
        startTime: String(startMs),
        endTime: String(endMs),
      }),
    })
    if (!resp.ok) throw new Error(`queryByAttrIds HTTP ${resp.status}`)
    const json = await resp.json()
    if (String(json.code) !== '0') throw new Error(json.message || 'queryByAttrIds error')
    return json.data || []
  }))
  const latest = {}
  let maxTs = 0
  for (const records of results) {
    if (!Array.isArray(records)) continue
    for (const rec of records) {
      const ts = Number(rec.time) || 0
      if (!ts) continue
      for (const [key, val] of Object.entries(rec)) {
        if (key === 'time' || val === null || val === undefined) continue
        const v = parseFloat(val)
        if (!Number.isFinite(v)) continue
        const prev = latest[key]
        if (!prev || ts > prev.ts) latest[key] = { ts, value: v }
        if (ts > maxTs) maxTs = ts
      }
    }
  }
  const currentMap = {}
  for (const [k, tv] of Object.entries(latest)) currentMap[k] = tv.value
  if (Object.keys(currentMap).length === 0) throw new Error('queryByAttrIds 返回空数据')
  realtimeSnapshot = {
    currentMap,
    timestamp: maxTs > 0 ? new Date(maxTs).toISOString() : new Date().toISOString(),
    fetchedAt: Date.now(),
    seq: realtimeStats.seq + 1,
  }
  realtimeStats.seq = realtimeSnapshot.seq
  realtimeStats.lastPollMs = Date.now() - t0
  realtimeStats.lastDataTs = maxTs
  realtimeStats.pointCount = Object.keys(currentMap).length
  realtimeStats.lastError = null
}

function startRealtimePoller() {
  if (!REALTIME_POLL_MS) return
  const tick = async () => {
    if (realtimePolling) return
    realtimePolling = true
    try {
      await pollRealtimeOnce()
    } catch (e) {
      realtimeStats.lastError = e.message
      console.error('[REALTIME] 短窗轮询失败（沿用旧快照）:', e.message)
    } finally {
      realtimePolling = false
    }
  }
  setTimeout(tick, 300)
  setInterval(tick, REALTIME_POLL_MS)
}
startRealtimePoller()

// 获取电流数据（优先从外部 API，失败则返回 null）
async function getCurrentData(line) {
  // 2#~5#ESP 点位未接入：返回 EHM 占位辊道，电流为 null（前端显示 -）
  if (isEhmPlaceholderLine(line)) {
    const currentData = {}
    const ts = new Date().toISOString()
    for (const r of await getEhmPlaceholderRollers(line)) {
      currentData[r.id] = { ...r, attr_id: null, current: null, timestamp: ts }
    }
    return currentData
  }
  const data = await getRollerData()
  let apiResult
  const realtimeFresh = REALTIME_POLL_MS > 0 && realtimeSnapshot &&
    (Date.now() - realtimeSnapshot.fetchedAt) <= Math.max(REALTIME_POLL_MS * 3, 5000)
  if (realtimeFresh) {
    apiResult = { currentMap: realtimeSnapshot.currentMap, timestamp: realtimeSnapshot.timestamp }
  } else {
    apiResult = await fetchCurrentDataFromApi()
  }
  const currentMap = apiResult.currentMap || {}
  const apiTimestamp = apiResult.timestamp || new Date().toISOString()
  const currentData = {}
  const seqCounters = {}
  
  data.forEach(item => {
    if (!matchLine(item, line)) {
      return
    }
    const attrId = parseInt(item.attr_id)
    // 过滤掉 ZS 组（GDMC 包含 ZS 的均为转速点位）
    if (item.GDMC && item.GDMC.includes('ZS')) {
      return
    }
    const current = currentMap[attrId]
    const is2150 = (item.GDMC || '').startsWith('2150')
    const desc = item.description || (is2150 ? item.instance_name : '')
    
    // 以台账 id 为键，2150 逐点位显示原始电流值
    currentData[item.id] = {
      id: parseInt(item.id),
      ...(is2150 ? { seq: seq2150(item, seqCounters) } : {}),
      ...(desc ? { desc } : {}),
      instance_name: item.instance_name,
      attr_id: attrId,
      current: current !== undefined ? current : null,
      group: item.GDMC,
      high_threshold: item.high_threshold || null,
      timestamp: apiTimestamp,
    }
  })
  
  return currentData
}

// 获取转速数据（组级）
async function fetchSpeedDataFromApi(line) {
  // 2#~5#ESP 转速点位未接入：返回空（避免误显示 1#ESP 转速）
  if (isEhmPlaceholderLine(line)) return {}
  // 检查缓存是否有效
  const now = Date.now()
  if (speedDataCache && (now - speedDataCacheTime) < CACHE_TTL_MS) {
    console.log(`[INFO] 使用缓存的转速数据，缓存时间: ${new Date(speedDataCacheTime).toLocaleString()}`)
    return speedDataCache
  }
  
  const data = await getRollerData()
  // 筛选转速点位（GDMC以ZS结尾）
  const speedItems = data.filter(item => item.GDMC && item.GDMC.endsWith('ZS') && item.attr_id && matchLine(item, line))

  const speedMap = {}

  for (const item of speedItems) {
    const attrId = parseInt(item.attr_id)
    const groupName = item.GDMC.replace('ZS', '')
    const speedValue = await fetchSinglePointData(attrId)
    if (speedValue !== null) {
      speedMap[groupName] = {
        group: groupName,
        instance_name: item.instance_name,
        attr_id: attrId,
        speed: speedValue,
      }
    }
  }

  // 更新缓存
  speedDataCache = speedMap
  speedDataCacheTime = now

  return speedMap
}

// API: 获取所有辊道信息
app.get('/api/rollers', async (req, res) => {
  try {
    const groups = await getRollersByGroup(req.query.line)
    res.json({
      code: 0,
      message: 'success',
      data: groups,
    })
  } catch (error) {
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 获取辊道电流数据
app.get('/api/current', async (req, res) => {
  try {
    const currentData = await getCurrentData(req.query.line)
    res.json({
      code: 0,
      message: 'success',
      data: currentData,
    })
  } catch (error) {
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 获取转速数据
app.get('/api/speed', async (req, res) => {
  try {
    const speedData = await fetchSpeedDataFromApi(req.query.line)
    res.json({
      code: 0,
      message: 'success',
      data: speedData,
    })
  } catch (error) {
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 实时轮询状态（调试/压测用）
app.get('/api/realtime/status', (req, res) => {
  res.json({
    code: 0,
    message: 'success',
    data: {
      ...realtimeStats,
      snapshotAgeMs: realtimeSnapshot ? Date.now() - realtimeSnapshot.fetchedAt : null,
      dataTimestamp: realtimeSnapshot ? realtimeSnapshot.timestamp : null,
    },
  })
})

// API: 获取指定组的电流数据
app.get('/api/current/:group', async (req, res) => {
  try {
    const group = req.params.group
    const currentData = await getCurrentData(req.query.line)
    const filtered = Object.values(currentData).filter(
      item => item.group === group
    )
    res.json({
      code: 0,
      message: 'success',
      data: filtered,
    })
  } catch (error) {
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// ==================== 设备台账维护（meter_ledger 表 CRUD）====================

// 台账行校验：设备名称/工段非空且限长，attr_id 必须为纯数字
function validateLedgerRow(body) {
  const errors = []
  const instance_name = String(body.instance_name || '').trim()
  const attr_id = String(body.attr_id || '').trim()
  const GDMC = String(body.GDMC || '').trim()
  if (!instance_name || instance_name.length > 64) errors.push('设备名称必填，不超过 64 字符')
  if (!/^\d+$/.test(attr_id)) errors.push('点位ID必须为纯数字')
  if (!GDMC || GDMC.length > 32) errors.push('工段编码(GDMC)必填，不超过 32 字符')
  const description = String(body.description || '').trim()
  if (description.length > 255) errors.push('点位描述不超过 255 字符')
  return { errors, row: { instance_name, attr_id, GDMC, description } }
}

// API: 台账列表（line=2150/ESP 筛选，kw 模糊匹配名称/点位ID/工段）
app.get('/api/ledger', async (req, res) => {
  try {
    const { line, kw } = req.query
    const data = await getRollerData()
    let rows = data.map(item => {
      const is2150 = (item.GDMC || '').startsWith('2150')
      return {
        id: parseInt(item.id),
        instance_name: item.instance_name,
        attr_id: item.attr_id,
        GDMC: item.GDMC,
        line: is2150 ? '2150' : 'ESP',
        desc: item.description || '',
      }
    })
    if (line === '2150') rows = rows.filter(r => r.line === '2150')
    else if (line) rows = rows.filter(r => r.line !== '2150')
    if (kw) {
      const k = String(kw).trim().toLowerCase()
      if (k) rows = rows.filter(r =>
        r.instance_name.toLowerCase().includes(k) ||
        String(r.attr_id).includes(k) ||
        (r.GDMC || '').toLowerCase().includes(k) ||
        (r.desc || '').toLowerCase().includes(k))
    }
    // 补充更新时间（缓存回退 CSV 时查不到则置空，不阻断列表）
    try {
      const connection = await pool.getConnection()
      try {
        const [tsRows] = await connection.execute('SELECT id, updated_at FROM meter_ledger')
        const tsMap = Object.fromEntries(tsRows.map(r => [r.id, r.updated_at]))
        rows.forEach(r => { r.updated_at = tsMap[r.id] || null })
      } finally {
        connection.release()
      }
    } catch (e) {
      rows.forEach(r => { r.updated_at = null })
    }
    res.json({ code: 0, message: 'success', data: rows })
  } catch (error) {
    console.error('查询台账失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: [] })
  }
})

// API: 新增台账行（id 自增：现有最大 id+1）
app.post('/api/ledger', async (req, res) => {
  try {
    const { errors, row } = validateLedgerRow(req.body || {})
    if (errors.length) {
      return res.status(400).json({ code: 400, message: errors.join('；'), data: null })
    }
    const connection = await pool.getConnection()
    try {
      const [maxRows] = await connection.execute('SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM meter_ledger')
      const id = maxRows[0].next_id
      await connection.execute(
        'INSERT INTO meter_ledger (id, instance_name, attr_id, GDMC, description) VALUES (?, ?, ?, ?, ?)',
        [id, row.instance_name, row.attr_id, row.GDMC, row.description || null]
      )
      invalidateLedgerCache()
      console.log(`[台账] 新增 id=${id} ${row.instance_name} attr_id=${row.attr_id} GDMC=${row.GDMC}`)
      res.json({ code: 0, message: '新增成功', data: { id, ...row } })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('新增台账失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 批量导入台账行（前端粘贴/文件解析后提交；按设备名称判重，mode=skip 跳过已存在 / overwrite 覆盖已存在）
app.post('/api/ledger/bulk', async (req, res) => {
  try {
    const { rows, mode } = req.body || {}
    if (!Array.isArray(rows) || rows.length === 0) {
      return res.status(400).json({ code: 400, message: 'rows 必须为非空数组', data: null })
    }
    if (rows.length > 2000) {
      return res.status(400).json({ code: 400, message: '单次导入不超过 2000 行', data: null })
    }
    const importMode = mode === 'overwrite' ? 'overwrite' : 'skip'
    const connection = await pool.getConnection()
    try {
      const [existing] = await connection.execute('SELECT id, instance_name FROM meter_ledger')
      const byName = Object.fromEntries(existing.map(r => [r.instance_name, r.id]))
      let nextId = existing.reduce((m, r) => Math.max(m, r.id), 0) + 1
      let inserted = 0
      let updated = 0
      let skipped = 0
      const errors = []
      for (let i = 0; i < rows.length; i++) {
        const { errors: rowErrors, row } = validateLedgerRow(rows[i] || {})
        if (rowErrors.length) {
          errors.push(`第 ${i + 1} 行: ${rowErrors.join('；')}`)
          continue
        }
        const hitId = byName[row.instance_name]
        if (hitId !== undefined) {
          if (importMode === 'skip') {
            skipped++
            continue
          }
          await connection.execute(
            'UPDATE meter_ledger SET attr_id = ?, GDMC = ?, description = ? WHERE id = ?',
            [row.attr_id, row.GDMC, row.description || null, hitId]
          )
          updated++
        } else {
          await connection.execute(
            'INSERT INTO meter_ledger (id, instance_name, attr_id, GDMC, description) VALUES (?, ?, ?, ?, ?)',
            [nextId, row.instance_name, row.attr_id, row.GDMC, row.description || null]
          )
          byName[row.instance_name] = nextId
          nextId++
          inserted++
        }
      }
      if (inserted || updated) invalidateLedgerCache()
      console.log(`[台账] 批量导入 mode=${importMode} 新增${inserted} 覆盖${updated} 跳过${skipped} 失败${errors.length}`)
      res.json({
        code: 0,
        message: '导入完成',
        data: { mode: importMode, inserted, updated, skipped, failed: errors.length, errors: errors.slice(0, 50) },
      })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('批量导入台账失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 修改台账行（设备名称/点位ID/工段）
app.put('/api/ledger/:id', async (req, res) => {
  try {
    const id = parseInt(req.params.id)
    if (!Number.isInteger(id)) {
      return res.status(400).json({ code: 400, message: '无效的台账 ID', data: null })
    }
    const { errors, row } = validateLedgerRow(req.body || {})
    if (errors.length) {
      return res.status(400).json({ code: 400, message: errors.join('；'), data: null })
    }
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        'UPDATE meter_ledger SET instance_name = ?, attr_id = ?, GDMC = ?, description = ? WHERE id = ?',
        [row.instance_name, row.attr_id, row.GDMC, row.description || null, id]
      )
      if (result.affectedRows === 0) {
        return res.status(404).json({ code: 404, message: '台账记录不存在', data: null })
      }
      invalidateLedgerCache()
      console.log(`[台账] 修改 id=${id} → ${row.instance_name} attr_id=${row.attr_id} GDMC=${row.GDMC}`)
      res.json({ code: 0, message: '修改成功', data: { id, ...row } })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('修改台账失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 删除台账行
app.delete('/api/ledger/:id', async (req, res) => {
  try {
    const id = parseInt(req.params.id)
    if (!Number.isInteger(id)) {
      return res.status(400).json({ code: 400, message: '无效的台账 ID', data: null })
    }
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute('DELETE FROM meter_ledger WHERE id = ?', [id])
      if (result.affectedRows === 0) {
        return res.status(404).json({ code: 404, message: '台账记录不存在', data: null })
      }
      invalidateLedgerCache()
      console.log(`[台账] 删除 id=${id}`)
      res.json({ code: 0, message: '删除成功', data: { id } })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('删除台账失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// ==================== 高电流阈值配置 ====================

// 阈值校验：必填、数字、范围 1.0~99.0 A
function validateThreshold(value) {
  const num = parseFloat(value)
  if (isNaN(num) || num < 1.0 || num > 99.0) return '阈值必须为 1.0~99.0 之间的数字(A)'
  return null
}

// API: 获取所有点位阈值列表（支持 line=ESP|2150 筛选）
app.get('/api/thresholds', async (req, res) => {
  try {
    const { line } = req.query
    const data = await getRollerData()
    let rows = data.map(item => {
      const is2150 = (item.GDMC || '').startsWith('2150')
      return {
        id: parseInt(item.id),
        instance_name: item.instance_name,
        attr_id: item.attr_id,
        GDMC: item.GDMC,
        line: is2150 ? '2150' : 'ESP',
        high_threshold: item.high_threshold,
      }
    })
    if (line === '2150') rows = rows.filter(r => r.line === '2150')
    else if (line === 'ESP') rows = rows.filter(r => r.line !== '2150')
    res.json({ code: 0, message: 'success', data: rows })
  } catch (error) {
    console.error('查询阈值失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: [] })
  }
})

// API: 修改单点位高电流阈值
app.put('/api/thresholds/:id', async (req, res) => {
  try {
    const id = parseInt(req.params.id)
    if (!Number.isInteger(id)) {
      return res.status(400).json({ code: 400, message: '无效的点位 ID', data: null })
    }
    const err = validateThreshold(req.body?.high_threshold)
    if (err) return res.status(400).json({ code: 400, message: err, data: null })
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        'UPDATE meter_ledger SET high_threshold = ? WHERE id = ?',
        [parseFloat(req.body.high_threshold), id]
      )
      if (result.affectedRows === 0) {
        return res.status(404).json({ code: 404, message: '点位不存在', data: null })
      }
      invalidateLedgerCache()
      console.log(`[阈值] 修改 id=${id} high_threshold=${req.body.high_threshold}A`)
      res.json({ code: 0, message: '保存成功', data: { id, high_threshold: parseFloat(req.body.high_threshold) } })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('修改阈值失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 批量更新高电流阈值
app.put('/api/thresholds/bulk', async (req, res) => {
  try {
    const { items } = req.body || {}
    if (!Array.isArray(items) || items.length === 0) {
      return res.status(400).json({ code: 400, message: 'items 必须为非空数组', data: null })
    }
    if (items.length > 1000) {
      return res.status(400).json({ code: 400, message: '单次不超过 1000 条', data: null })
    }
    const connection = await pool.getConnection()
    try {
      let updated = 0
      const errors = []
      for (const item of items) {
        const id = parseInt(item.id)
        if (!Number.isInteger(id)) {
          errors.push(`无效 ID: ${item.id}`)
          continue
        }
        const err = validateThreshold(item.high_threshold)
        if (err) {
          errors.push(`id=${id}: ${err}`)
          continue
        }
        await connection.execute(
          'UPDATE meter_ledger SET high_threshold = ? WHERE id = ?',
          [parseFloat(item.high_threshold), id]
        )
        updated++
      }
      if (updated) invalidateLedgerCache()
      console.log(`[阈值] 批量更新 成功${updated} 失败${errors.length}`)
      res.json({ code: 0, message: '批量更新完成', data: { updated, failed: errors.length, errors: errors.slice(0, 20) } })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('批量更新阈值失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 获取设备统计
app.get('/api/stats/equipment', async (req, res) => {
  try {
    const line = req.query.line
    // 2#~5#ESP 点位未接入：按 EHM 台账统计，无电流数据故故障数为 0
    if (isEhmPlaceholderLine(line)) {
      const groups = await getRollersByGroup(line)
      const totalRollers = Object.values(groups).reduce((s, rs) => s + rs.length, 0)
      const totalGroups = Object.keys(groups).length
      res.json({
        code: 0,
        message: 'success',
        data: {
          totalGroups,
          faultGroups: 0,
          normalGroups: totalGroups,
          totalRollers,
          faultRollers: 0,
          normalRollers: totalRollers,
        },
      })
      return
    }
    const groups = await getRollersByGroup(line)
    // 过滤掉转速组（组名包含 ZS）
    const filteredGroups = Object.fromEntries(
      Object.entries(groups).filter(([name]) => !name.includes('ZS'))
    )
    const groupNames = Object.keys(filteredGroups)
    // 逐点位电流原始值（1ESP 与 2150 均为单点值，不做聚合计算）
    const rollerCurrent = await getCurrentData(line)
    const totalRollers = Object.values(filteredGroups).reduce((s, rs) => s + rs.length, 0)
    
    let faultRollers = 0
    
    Object.values(rollerCurrent).forEach(item => {
      const threshold = item.high_threshold || 6.0
      if (item.current !== null && item.current !== undefined && item.current > threshold) {
        faultRollers++
      }
    })
    
    // 统计故障组（只统计非转速组）
    let faultGroups = 0
    for (const [, rollers] of Object.entries(filteredGroups)) {
      let hasFault = false
      for (const roller of rollers) {
        const rd = rollerCurrent[roller.id]
        const threshold = rd?.high_threshold || 6.0
        if (rd?.current !== null && rd?.current !== undefined && rd.current > threshold) {
          hasFault = true
          break
        }
      }
      if (hasFault) faultGroups++
    }
    
    res.json({
      code: 0,
      message: 'success',
      data: {
        totalGroups: groupNames.length,
        faultGroups,
        normalGroups: groupNames.length - faultGroups,
        totalRollers,
        faultRollers,
        normalRollers: totalRollers - faultRollers,
      },
    })
  } catch (error) {
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 获取报警统计
app.get('/api/stats/alarm', async (req, res) => {
  try {
    const { period = 'month', line } = req.query
    const table = alertTable(line)
    let timeSql
    if (period === 'day') {
      timeSql = 'CURDATE()'
    } else if (period === 'week') {
      timeSql = 'DATE_SUB(NOW(), INTERVAL 7 DAY)'
    } else {
      // month = 自然月（当月1号至今）
      timeSql = "DATE_FORMAT(NOW(), '%Y-%m-01 00:00:00')"
    }

    const connection = await pool.getConnection()
    try {
      const alertTypes = ['跳闸报警', '严重跳闸报警', '卡阻报警', '高电流报警', '电流持续升高']
      const result = {}
      
      for (const type of alertTypes) {
        const [pendingRows] = await connection.execute(
          `SELECT COUNT(*) as count FROM ${table} WHERE alert_type = ? AND status = 'unconfirmed' AND alert_time >= ${timeSql}`,
          [type]
        )
        const [processedRows] = await connection.execute(
          `SELECT COUNT(*) as count FROM ${table} WHERE alert_type = ? AND status = 'confirmed' AND alert_time >= ${timeSql}`,
          [type]
        )
        result[type] = {
          pending: pendingRows[0].count,
          processed: processedRows[0].count,
        }
      }
      
      res.json({
        code: 0,
        message: 'success',
        data: {
          total: Object.values(result).reduce((s, r) => s + r.pending + r.processed, 0),
          pending: Object.values(result).reduce((s, r) => s + r.pending, 0),
          processed: Object.values(result).reduce((s, r) => s + r.processed, 0),
          ignored: 0,
          byType: result,
        },
      })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('查询报警统计失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 报警排行前五（按辊道统计告警次数）
app.get('/api/stats/alarm-rank', async (req, res) => {
  try {
    const { period = 'day', line } = req.query
    const table = alertTable(line)
    let intervalSql
    if (period === 'day') {
      intervalSql = 'CURDATE()'
    } else if (period === 'week') {
      intervalSql = 'DATE_SUB(NOW(), INTERVAL 7 DAY)'
    } else {
      // month = 自然月（当月1号至今）
      intervalSql = "DATE_FORMAT(NOW(), '%Y-%m-01 00:00:00')"
    }

    const connection = await pool.getConnection()
    try {
      const [rows] = await connection.execute(
        `SELECT instance_name,
                COUNT(*) as total_count,
                SUM(CASE WHEN alert_type = '跳闸报警' OR alert_type = '严重跳闸报警' THEN 1 ELSE 0 END) as trip_count,
                SUM(CASE WHEN alert_type = '卡阻报警' THEN 1 ELSE 0 END) as block_count,
                SUM(CASE WHEN alert_type = '电流持续升高' OR alert_type = '高电流报警' THEN 1 ELSE 0 END) as warn_count
         FROM ${table}
         WHERE alert_time >= ${intervalSql} AND duration >= 3
         GROUP BY instance_name
         ORDER BY total_count DESC
         LIMIT 5`
      )
      res.json({ code: 0, message: 'success', data: rows })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('查询报警排行失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 获取更换统计（基于 EHM 上下机数据，支持 line 产线过滤）
app.get('/api/stats/replace', async (req, res) => {
  try {
    const data = await getEhmData()
    const line = req.query.line || null
    const matchLine = p => !line || line === 'all' || lineOfPath(p) === line
    const rows = (data.rows || []).filter(r => !line || line === 'all' || (r.line || DEFAULT_LINE) === line)
    const histIndex = data.histIndex || {}
    
    // 当前在线辊道/电机数量
    const rollOnline = rows.length
    const motorOnline = rows.filter(r => r.motor_code).length
    
    // 本月更换统计（从 histIndex 统计本月 downloadTime）
    const now = new Date()
    const monthStart = new Date(now.getFullYear(), now.getMonth(), 1).toISOString().slice(0, 10)
    
    let rollReplacedMonth = 0
    let motorReplacedMonth = 0
    
    for (const [nodeCode, records] of Object.entries(histIndex)) {
      for (const rec of records) {
        if ((rec.isDownload === 1 || rec.isDownload === '1') && rec.downloadTime) {
          if (!matchLine(rec.nodePath)) continue
          const dlDate = (rec.downloadTime || '').slice(0, 10)
          if (dlDate >= monthStart) {
            // 判断是辊道还是电机（根据 nodePath 段数）
            const segLen = (rec.nodePath || '').split('/').length
            if (segLen === 6) rollReplacedMonth++
            else if (segLen === 7) motorReplacedMonth++
          }
        }
      }
    }
    
    // 接近更换（使用率 >= 80%）
    const rollWarn = rows.filter(r => r.roll_ratio >= 80 && r.roll_ratio < 100).length
    const rollOver = rows.filter(r => r.roll_ratio >= 100).length
    const motorWarn = rows.filter(r => r.motor_ratio >= 80 && r.motor_ratio < 100).length
    const motorOver = rows.filter(r => r.motor_ratio >= 100).length
    
    res.json({
      code: 0, message: 'success',
      data: {
        // 辊道
        rollOnline,
        rollReplacedMonth,
        rollWarn,
        rollOver,
        rollTotal: rollOnline + rollReplacedMonth,
        rollReplaceRate: rollOnline > 0 ? Math.round((rollReplacedMonth / rollOnline) * 100) : 0,
        // 电机
        motorOnline,
        motorReplacedMonth,
        motorWarn,
        motorOver,
        motorTotal: motorOnline + motorReplacedMonth,
        motorReplaceRate: motorOnline > 0 ? Math.round((motorReplacedMonth / motorOnline) * 100) : 0,
        // 兼容旧字段
        channelReplaced: rollReplacedMonth,
        channelSuggest: rollWarn + rollOver,
        motorReplaced: motorReplacedMonth,
        motorSuggest: motorWarn + motorOver,
        monthlyReplace: rollReplacedMonth + motorReplacedMonth,
        replaceRollers: rollReplacedMonth,
      },
    })
  } catch (error) {
    console.error('更换统计失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// 根据产线参数确定报警表名
function alertTable(line) {
  return (line === '2150') ? 'roller_alerts_2150' : 'roller_alerts'
}

// API: 获取报警记录（从数据库读取，支持 line 参数切换 ESP/2150 独立表）
app.get('/api/alarms', async (req, res) => {
  try {
    const { status, startTime, endTime, line } = req.query
    const table = alertTable(line)
    const connection = await pool.getConnection()
    try {
      // 通过 instance_name 关联台账解析真实 attr_id：报警表未存 attr_id（尤其 2150 卷取机点位），
      // 若返回 null，前端需依赖异步加载的 /api/current 名称映射，冷启动或映射缺失时历史曲线会查不到电流
      let query = `SELECT id, instance_name, alert_type, alert_time, start_time, end_time, duration, description, status,
         (SELECT m.attr_id FROM meter_ledger m WHERE m.instance_name = ${table}.instance_name LIMIT 1) AS ledger_attr_id
         FROM ${table}
         WHERE duration >= 3`
      const params = []
      
      // 按状态筛选
      if (status === 'unconfirmed') {
        query += ` AND (status IS NULL OR status = 'unconfirmed')`
      } else if (status === 'confirmed') {
        query += ` AND status = 'confirmed'`
      }
      
      // 按时间范围筛选
      if (startTime) {
        query += ` AND alert_time >= ?`
        params.push(startTime)
      }
      if (endTime) {
        query += ` AND alert_time <= ?`
        params.push(endTime)
      }
      
      query += ` ORDER BY alert_time DESC`
      
      const [rows] = await connection.execute(query, params)
      
      res.json({
        code: 0,
        message: 'success',
        data: rows.map(row => ({
          id: row.id,
          attrId: row.ledger_attr_id ? parseInt(row.ledger_attr_id) : null,
          instanceName: row.instance_name,
          groupName: null,
          alertType: row.alert_type,
          alertTime: row.alert_time,
          startTime: row.start_time,
          endTime: row.end_time,
          duration: row.duration,
          description: row.description,
          status: row.status || 'unconfirmed',
        })),
      })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('查询报警记录失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: [] })
  }
})

// API: 确认单条报警
app.post('/api/alarms/:id/acknowledge', async (req, res) => {
  try {
    const { id } = req.params
    const table = alertTable(req.body?.line || req.query?.line)
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        `UPDATE ${table} SET status = 'confirmed' WHERE id = ?`,
        [id]
      )
      if (result.affectedRows > 0) {
        res.json({ code: 0, message: '确认成功', data: { id } })
      } else {
        res.status(404).json({ code: 404, message: '报警记录不存在', data: null })
      }
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('确认报警失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 确认全部报警
app.post('/api/alarms/acknowledge-all', async (req, res) => {
  try {
    const table = alertTable(req.body?.line || req.query?.line)
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        `UPDATE ${table} SET status = 'confirmed' 
         WHERE (status IS NULL OR status != 'confirmed')`
      )
      res.json({ code: 0, message: '全部确认成功', data: { affectedRows: result.affectedRows } })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('全部确认报警失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 清空已确认报警（必须在 :id 路由之前，否则 Express 会把 'clear-confirmed' 当作 id 参数）
app.delete('/api/alarms/clear-confirmed', async (req, res) => {
  try {
    const table = alertTable(req.query?.line)
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        `DELETE FROM ${table} WHERE status = 'confirmed'`
      )
      res.json({ code: 0, message: '清空已确认报警成功', data: { affectedRows: result.affectedRows } })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('清空已确认报警失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 删除单条报警
app.delete('/api/alarms/:id', async (req, res) => {
  try {
    const { id } = req.params
    const table = alertTable(req.query?.line)
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        `DELETE FROM ${table} WHERE id = ?`,
        [id]
      )
      if (result.affectedRows > 0) {
        res.json({ code: 0, message: '删除成功', data: { id } })
      } else {
        res.status(404).json({ code: 404, message: '报警记录不存在', data: null })
      }
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('删除报警失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// ==================== 分段查询工具函数 ====================
const QUERY_API_URL = 'https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/queryByAttrIds?appKey=240622160158015900001'
// 每点位上限 10000 条，采样率 ~2条/秒 → 安全分段 45 分钟
const CHUNK_MS = 45 * 60 * 1000

async function querySegmented(attrIds, startMs, endMs) {
  const chunks = []
  for (let s = startMs; s < endMs; s += CHUNK_MS) {
    chunks.push([s, Math.min(s + CHUNK_MS - 1, endMs)])
  }
  const resultMap = {}
  for (const id of attrIds) resultMap[String(id)] = []

  // 并行查询，最多 5 并发
  const CONCURRENCY = 5
  const fetchChunk = async ([cs, ce]) => {
    const mapPayload = {}
    for (const id of attrIds) mapPayload[String(id)] = null
    const payload = { map: mapPayload, startTime: String(cs), endTime: String(ce) }
    const resp = await fetch(QUERY_API_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    if (!resp.ok) return []
    const d = await resp.json()
    if (String(d.code) !== '0') return []
    return Array.isArray(d.data) ? d.data : []
  }

  // 分批并发执行
  for (let i = 0; i < chunks.length; i += CONCURRENCY) {
    const batch = chunks.slice(i, i + CONCURRENCY)
    const results = await Promise.all(batch.map(c => fetchChunk(c).catch(() => [])))
    for (const items of results) {
      for (const item of items) {
        const timeVal = item.time
        if (!timeVal) continue
        for (const id of attrIds) {
          const idStr = String(id)
          if (item[idStr] !== undefined && item[idStr] !== null) {
            resultMap[idStr].push({
              attrId: parseInt(id),
              currentValue: parseFloat(item[idStr]),
              recordTime: new Date(parseInt(timeVal)).toISOString(),
            })
          }
        }
      }
    }
  }
  // 按时间排序
  for (const id of Object.keys(resultMap)) {
    resultMap[id].sort((a, b) => new Date(a.recordTime).getTime() - new Date(b.recordTime).getTime())
  }
  return resultMap
}

// API: 获取历史数据（分段查询，无数据量上限）
app.get('/api/history', async (req, res) => {
  try {
    const { attrId, startTime, endTime } = req.query
    
    if (!attrId) {
      return res.status(400).json({ code: 400, message: '缺少 attrId 参数', data: [] })
    }
    
    let startMs, endMs
    if (startTime && endTime) {
      startMs = new Date(startTime).getTime()
      endMs = new Date(endTime).getTime()
    } else {
      endMs = Date.now()
      startMs = endMs - 6 * 60 * 60 * 1000
    }
    
    console.log(`[INFO] 查询历史数据: attrId=${attrId}, 时间: ${new Date(startMs).toLocaleString()} ~ ${new Date(endMs).toLocaleString()}`)
    
    const result = await querySegmented([parseInt(attrId)], startMs, endMs)
    const attrIdStr = String(attrId)
    const historyData = result[attrIdStr] || []
    
    console.log(`[INFO] 历史数据查询成功: ${historyData.length} 条记录`)
    
    res.json({ code: 0, message: 'success', data: historyData })
  } catch (error) {
    console.error('查询历史数据失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: [] })
  }
})

// API: 批量获取多个点位的历史数据（分段查询，无数据量上限）
app.post('/api/history/batch', async (req, res) => {
  try {
    const { attrIds, startTime, endTime } = req.body
    
    if (!attrIds || !Array.isArray(attrIds) || attrIds.length === 0) {
      return res.status(400).json({ code: 400, message: '缺少 attrIds 参数', data: {} })
    }
    
    let startMs, endMs
    if (startTime && endTime) {
      startMs = new Date(startTime).getTime()
      endMs = new Date(endTime).getTime()
    } else {
      endMs = Date.now()
      startMs = endMs - 6 * 60 * 60 * 1000
    }
    
    console.log(`[INFO] 批量查询历史数据: attrIds=[${attrIds}], 时间: ${new Date(startMs).toLocaleString()} ~ ${new Date(endMs).toLocaleString()}`)
    
    const result = await querySegmented(attrIds.map(id => parseInt(id)), startMs, endMs)
    
    // 用原始 attrId 作为 key
    const resultMap = {}
    for (const id of attrIds) {
      resultMap[id] = result[String(id)] || []
    }
    
    const totalRecords = Object.values(resultMap).reduce((sum, arr) => sum + arr.length, 0)
    console.log(`[INFO] 批量历史数据查询成功: ${attrIds.length} 个点位, ${totalRecords} 条记录`)
    
    res.json({ code: 0, message: 'success', data: resultMap })
  } catch (error) {
    console.error('批量查询历史数据失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: {} })
  }
})

// ==================== EHM 辊道+电机健康度监控 ====================

const EHM_API = 'https://ehm.rizhaosteel.com/device/material/material/api/online/get/page'
const EHM_PAGE_SIZE = 500
const EHM_INTERVAL = 400
const EHM_RETRIES = 3
const EHM_TIMEOUT = 60000
const MOTOR_CYCLE = 730
const ROLL_CYCLE_FALLBACK = 1637
const WARN_RATIO = 0.80
const OVER_RATIO = 1.00
const EHM_CACHE_TTL = 30 * 60 * 1000 // 30 min
const ROLL_DIAMETER_M = 0.2 // 辊径 200mm
const EFFECTIVE_RPM = 3.324 // 有效均速 = 运转均速3.597 × 运转率0.924
const KM_PER_DAY = EFFECTIVE_RPM * Math.PI * ROLL_DIAMETER_M * 1440 / 1000 // ≈3.01 km/天
const PATH_KW = ['1#ESP', '层流冷却']

// 辊道分组大小（用于 instance_name ↔ grp/seq 映射，仅 1#ESP）
const GROUP_SIZES = { G1: 48, G2: 46, G3: 46 }

// 产线配置：路径第 3 段为产线名；辊道/电机来源物料与路径关键词
// 1-3#ESP 物料"层冷辊道"；4/5#ESP 物料"层冷输送辊"；2150 物料"输出辊道"（本地过滤层冷区域）
const EHM_LINES = [
  { line: '1#ESP', pathKw: ['1#ESP', '层流冷却'] },
  { line: '2#ESP', pathKw: ['2#ESP', '层流冷却'] },
  { line: '3#ESP', pathKw: ['3#ESP', '层流冷却'] },
  { line: '4#ESP', pathKw: ['4#ESP', '层流冷却'] },
  { line: '5#ESP', pathKw: ['5#ESP', '层流冷却'] },
  { line: '2150', pathKw: ['2150带钢生产线', '层流冷却区域'] },
]
const DEFAULT_LINE = '1#ESP'

// 从 nodePath 提取产线名（第 3 段）
function lineOfPath(p) {
  return (p || '').split('/')[2] || ''
}

// 2150 组名规范化：层流冷却输出辊道（N）组 → GN
function norm2150Group(g) {
  const m = (g || '').match(/（(\d+)）/)
  return m ? `G${m[1]}` : g
}

let _ehm = { ts: 0, rows: [], meta: {}, histIndex: {}, error: null }

async function ehmPost(condition = {}, page = 1, pageSize = EHM_PAGE_SIZE) {
  const body = { currentPage: page, pageSize }
  for (const [k, v] of Object.entries(condition)) {
    if (k !== 'currentPage' && k !== 'pageSize') body[k] = v
  }
  for (let attempt = 1; attempt <= EHM_RETRIES; attempt++) {
    try {
      const resp = await fetch(EHM_API, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json;charset=UTF-8' },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(EHM_TIMEOUT),
      })
      const data = await resp.json()
      if (data.code === 0 || data.code === '0') return data.data || {}
      console.log(`[EHM] p=${page} a=${attempt} code=${data.code}`)
    } catch (e) {
      console.log(`[EHM] p=${page} a=${attempt} err=${e.message}`)
    }
    if (attempt < EHM_RETRIES) await new Promise(r => setTimeout(r, 800 * attempt))
  }
  return null
}

async function ehmFetchAll(condition = {}) {
  const rows = []
  let page = 1
  while (true) {
    const data = await ehmPost(condition, page)
    if (!data) break
    const batch = data.rows || []
    rows.push(...batch)
    const total = data.totalCount || 0
    if (page % 10 === 0) console.log(`[EHM] p=${page} rows=${rows.length}/${total}`)
    if (!batch.length || rows.length >= total) break
    page++
    await new Promise(r => setTimeout(r, EHM_INTERVAL))
  }
  return rows
}

function inScope(row, pathKw = PATH_KW) {
  const p = row.nodePath || ''
  return p && pathKw.every(k => p.includes(k))
}

function num(row, name) {
  const v = row[name]
  if (v == null || v === '') return 0
  const n = parseFloat(v)
  return isNaN(n) ? 0 : n
}

// 在线天数兜底：EHM 个别记录 onlineDuration 未维护，按上机时间距今推算
function onlineDays(r) {
  const d = num(r, 'onlineDuration')
  if (d > 0) return d
  const ut = r.uploadTime
  if (!ut) return 0
  const t = new Date(String(ut).replace(' ', 'T')).getTime()
  if (isNaN(t)) return 0
  return Math.max(0, (Date.now() - t) / 86400000)
}

function status(days, cycle) {
  if (!cycle || cycle <= 0) return [null, null]
  const ratio = days / cycle
  if (ratio >= OVER_RATIO) return ['超期', ratio]
  if (ratio >= WARN_RATIO) return ['预警', ratio]
  return ['正常', ratio]
}

function median(vals) {
  const sorted = vals.filter(v => v && v > 0).sort((a, b) => a - b)
  if (!sorted.length) return 0
  const mid = Math.floor(sorted.length / 2)
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2
}

function buildHistIndex(rollsRaw, motorsRaw) {
  const fields = [
    'nodeCode', 'nodeName', 'nodePath', 'matCode', 'matNameSpec',
    'entityCode', 'statusName', 'isDownload',
    'uploadTime', 'downloadTime', 'onlineDuration',
    'actualReplaceCyc', 'theoryReplaceCyc',
    'uploadCode', 'downloadCode', 'downloadReasonName', 'downloadUserName',
    'creatorName', 'orgName', 'maintOrgName',
  ]
  // Step 1: Dedup by (entityCode + uploadTime) — same device, same install event
  const seen = new Set()
  const deduped = []
  for (const r of [...rollsRaw, ...motorsRaw]) {
    const ec = r.entityCode
    if (!ec) continue
    const ut = r.uploadTime || ''
    const key = `${ec}||${ut}`
    if (seen.has(key)) continue
    seen.add(key)
    const rec = {}
    for (const f of fields) rec[f] = r[f] ?? null
    if (!rec.onlineDuration && rec.actualReplaceCyc) {
      rec.onlineDuration = rec.actualReplaceCyc
    }
    deduped.push(rec)
  }
  // Step 2: Group by nodeCode for drill-down
  const byNode = {}
  for (const rec of deduped) {
    const code = rec.nodeCode
    if (!code) continue
    if (!byNode[code]) byNode[code] = []
    byNode[code].push(rec)
  }
  for (const code of Object.keys(byNode)) {
    byNode[code].sort((a, b) => (b.uploadTime || '').localeCompare(a.uploadTime || ''))
  }
  // Step 3: Also keep byEntity for entityCode lookup
  const byEntity = {}
  for (const rec of deduped) {
    const ec = rec.entityCode
    if (!byEntity[ec] || (rec.uploadTime || '') > (byEntity[ec].uploadTime || '')) {
      byEntity[ec] = rec
    }
  }
  return { byNode, byEntity }
}

// 从 roller_alerts 表查询每个辊道的报警统计
async function getAlarmStatsByRoller() {
  const stats = {} // key: "G1/1", value: { count, last_time }
  try {
    const connection = await pool.getConnection()
    try {
      const [rows] = await connection.execute(
        `SELECT instance_name, COUNT(*) as cnt, MAX(alert_time) as last_time
         FROM roller_alerts
         WHERE duration >= 3
         GROUP BY instance_name`
      )
      // 映射 instance_name → grp/seq：优先用 DB 映射表（人工校正），无则回退 GROUP_SIZES 连续推算
      let nameToKey = {}
      try {
        const map = await getRollerStatusMap()
        for (const m of Object.values(map)) {
          if (m.instance_name) nameToKey[m.instance_name.toLowerCase()] = `${m.grp}/${m.seq}`
        }
      } catch { /* 表不存在/DB异常时回退推算 */ }
      const groupOrder = Object.keys(GROUP_SIZES)
      for (const row of rows) {
        const name = row.instance_name || ''
        let key = nameToKey[name.toLowerCase()]
        if (!key) {
          const match = name.match(/^LcRt(\d+)$/i)
          if (!match) continue
          const idx = parseInt(match[1])
          let offset = 0
          for (const grp of groupOrder) {
            const size = GROUP_SIZES[grp]
            // EHM seq 为全局连续编号（G2 从 49 起），key 直接用 LcRt 号
            if (idx <= offset + size) { key = `${grp}/${idx}`; break }
            offset += size
          }
        }
        if (key) {
          stats[key] = {
            count: row.cnt,
            last_time: row.last_time ? new Date(row.last_time).toISOString().slice(0, 19).replace('T', ' ') : null,
          }
        }
      }
    } finally {
      connection.release()
    }
  } catch (e) {
    console.log('[EHM] 报警统计查询失败:', e.message)
  }
  return stats
}

function processEhm(rollsRaw, motorsRaw, alarmStats = {}) {
  const t0 = Date.now()
  const { byNode: histIndex, byEntity } = buildHistIndex(rollsRaw, motorsRaw)
  const hist = {}
  for (const [k, v] of Object.entries(histIndex)) hist[k] = v.length

  const rows = []
  const lineMetas = {}
  for (const cfg of EHM_LINES) {
    const is2150 = cfg.line === '2150'
    // 辊道基准：本产线已下机件实际更换周期中位数（各产线物料/工况不同，分开算）
    const actuals = rollsRaw
      .filter(r => inScope(r, cfg.pathKw) && (r.isDownload === 1 || r.isDownload === '1'))
      .map(r => num(r, 'actualReplaceCyc'))
    const rollCycle = Math.round(median(actuals) * 10) / 10 || ROLL_CYCLE_FALLBACK
    const rollCycleSrc = rollCycle !== ROLL_CYCLE_FALLBACK
      ? `实际更换周期中位数(${actuals.filter(v => v > 0).length} 件样本)` : '兜底值'

    // 辊道本体：6 段路径；ESP 序号为纯数字，2150 为"输出辊道装配N-M"
    const rolls = {}; let rollDup = 0
    for (const r of rollsRaw) {
      if (!inScope(r, cfg.pathKw)) continue
      const seg = (r.nodePath || '').split('/')
      if (seg.length !== 6) continue
      let grp, seq
      if (is2150) {
        const m = seg[5].match(/^输出辊道装配(\d+)-(\d+)$/)
        if (!m) continue
        grp = `G${m[1]}`; seq = parseInt(m[2])
      } else {
        if (!/^\d+$/.test(seg[5])) continue
        grp = seg[4]; seq = parseInt(seg[5])
      }
      const key = `${grp}/${seq}`
      if (rolls[key]) {
        rollDup++
        if (onlineDays(r) <= onlineDays(rolls[key])) continue
      }
      rolls[key] = r
    }

    // 电机：7 段路径且在役；2150 电机未录入标准电机物料，暂不关联
    const motors = {}; let motorDup = 0
    if (!is2150) {
      for (const r of motorsRaw) {
        if (r.isDownload !== 0 && r.isDownload !== '0') continue
        if (!inScope(r, cfg.pathKw)) continue
        const seg = (r.nodePath || '').split('/')
        if (seg.length !== 7 || !/^\d+$/.test(seg[5])) continue
        const key = `${seg[4]}/${seg[5]}`
        if (motors[key]) {
          motorDup++
          if (onlineDays(r) <= onlineDays(motors[key])) continue
        }
        motors[key] = r
      }
    }

    const noMotor = []
    for (const key of Object.keys(rolls).sort((a, b) => {
      const [ag, an] = a.split('/'); const [bg, bn] = b.split('/')
      return (parseInt(ag.slice(1)) || 0) - (parseInt(bg.slice(1)) || 0) || parseInt(an) - parseInt(bn)
    })) {
      const [grp, seqStr] = key.split('/')
      const seq = parseInt(seqStr)
      const roll = rolls[key], motor = motors[key]
      const rc = roll.nodeCode || ''
      const rd = Math.round(onlineDays(roll) * 10) / 10
      const [rs, rr] = status(rd, rollCycle)
      const mc = motor ? (motor.nodeCode || '') : null
      const md = motor ? Math.round(onlineDays(motor) * 10) / 10 : null
      const [ms, mr] = motor ? status(md, MOTOR_CYCLE) : [null, null]
      if (!motor) noMotor.push(`${grp}/${seq}`)
      rows.push({
        line: cfg.line,
        grp, seq,
        roll_code: rc || null,
        roll_upload: (roll.uploadTime || '').slice(0, 19) || null,
        roll_days: rd,
        roll_ratio: rr != null ? Math.round(rr * 1000) / 10 : null,
        roll_status: rs,
        roll_hist: hist[rc] || 0,
        roll_entity: roll.entityCode || null,
        roll_creator: roll.creatorName || null,
        roll_name: roll.matNameSpec || null,
        motor_code: mc,
        motor_upload: motor ? (motor.uploadTime || '').slice(0, 19) || null : null,
        motor_days: md,
        motor_ratio: mr != null ? Math.round(mr * 1000) / 10 : null,
        motor_status: ms,
        motor_hist: mc ? (hist[mc] || 0) : 0,
        motor_entity: motor ? (motor.entityCode || null) : null,
        motor_creator: motor ? (motor.creatorName || null) : null,
        mileage: rd > 0 ? Math.round(rd * KM_PER_DAY * 10) / 10 : null,
        alarm_count: cfg.line === DEFAULT_LINE ? (alarmStats[key]?.count || 0) : 0,
        last_alarm: cfg.line === DEFAULT_LINE ? (alarmStats[key]?.last_time || null) : null,
      })
    }
    lineMetas[cfg.line] = {
      roll_total: Object.keys(rolls).length,
      roll_dup: rollDup,
      motor_total: Object.keys(motors).length,
      motor_dup: motorDup,
      roll_cycle: rollCycle,
      roll_cycle_src: rollCycleSrc,
      no_motor: noMotor,
    }
  }

  const defMeta = lineMetas[DEFAULT_LINE]
  const meta = {
    updated_at: new Date().toISOString().slice(0, 19).replace('T', ' '),
    build_ms: Date.now() - t0,
    scope: EHM_LINES.map(c => c.line).join(','),
    lines: EHM_LINES.map(c => c.line),
    line_meta: lineMetas,
    roll_total: rows.length,
    roll_raw: rollsRaw.length,
    roll_dup: Object.values(lineMetas).reduce((s, m) => s + m.roll_dup, 0),
    motor_total: rows.filter(r => r.motor_code).length,
    motor_raw: motorsRaw.length,
    motor_dup: Object.values(lineMetas).reduce((s, m) => s + m.motor_dup, 0),
    roll_cycle: defMeta.roll_cycle,
    roll_cycle_src: defMeta.roll_cycle_src,
    motor_cycle: MOTOR_CYCLE,
    mileage_params: { diameter_mm: ROLL_DIAMETER_M * 1000, effective_rpm: EFFECTIVE_RPM, km_per_day: Math.round(KM_PER_DAY * 100) / 100 },
    warn_ratio: WARN_RATIO,
    over_ratio: OVER_RATIO,
    no_motor: defMeta.no_motor,
  }
  console.log(`[EHM] ${meta.roll_total} rollers, ${meta.motor_total} motors in ${meta.build_ms}ms`)
  return { rows, meta, histIndex, byEntity }
}

function sortRows(rows, sort = 'seq', order = 'asc') {
  const STATUS_ORD = { '超期': 3, '预警': 2, '正常': 1 }
  const LINE_ORD = Object.fromEntries(EHM_LINES.map((c, i) => [c.line, i]))
  const dir = order === 'desc' ? -1 : 1
  return [...rows].sort((a, b) => {
    let x, y
    if (sort === 'seq') { x = [a.line, a.grp, a.seq]; y = [b.line, b.grp, b.seq] }
    else { x = a[sort]; y = b[sort] }
    if (sort === 'seq') {
      const lc = (LINE_ORD[x[0]] ?? 99) - (LINE_ORD[y[0]] ?? 99)
      if (lc !== 0) return lc * dir
      const c = (parseInt(x[1].slice(1)) || 0) - (parseInt(y[1].slice(1)) || 0) || x[1].localeCompare(y[1])
      return c !== 0 ? c * dir : (x[2] - y[2]) * dir
    }
    if (sort?.endsWith('_status')) { x = STATUS_ORD[x] || 0; y = STATUS_ORD[y] || 0 }
    if (x == null && y == null) return 0
    if (x == null) return 1
    if (y == null) return -1
    if (typeof x === 'number' && typeof y === 'number') return (x - y) * dir
    return String(x).localeCompare(String(y)) * dir
  })
}

function filterRows(rows, group = 'all', statusFilter = 'all', kw = null, line = null) {
  let out = rows
  if (line && line !== 'all') out = out.filter(r => (r.line || DEFAULT_LINE) === line)
  if (group && group !== 'all') out = out.filter(r => r.grp === group)
  if (statusFilter && statusFilter !== 'all') {
    if (statusFilter === 'na') out = out.filter(r => r.motor_status == null)
    else {
      const label = { over: '超期', warn: '预警', ok: '正常' }[statusFilter]
      if (label) out = out.filter(r => r.motor_status === label || r.roll_status === label)
    }
  }
  if (kw) {
    const k = kw.trim().toLowerCase()
    if (k) out = out.filter(r =>
      (r.roll_code || '').toLowerCase().includes(k) ||
      (r.motor_code || '').toLowerCase().includes(k) ||
      `${r.grp}/${r.seq}`.toLowerCase().includes(k))
  }
  return out
}

function calcStats(rows) {
  const cnt = (field, label) => rows.filter(r => r[field] === label).length
  const cntNa = (field) => rows.filter(r => r[field] == null).length
  return {
    total: rows.length,
    motor: { '超期': cnt('motor_status', '超期'), '预警': cnt('motor_status', '预警'), '正常': cnt('motor_status', '正常'), '无电机': cntNa('motor_status') },
    roll: { '超期': cnt('roll_status', '超期'), '预警': cnt('roll_status', '预警'), '正常': cnt('roll_status', '正常'), '无数据': cntNa('roll_status') },
  }
}

const CSV_COLS = [
  ['line', '产线'], ['grp', '组'], ['seq', '辊道'],
  ['motor_code', '电机编码'], ['motor_upload', '电机上线日期'],
  ['motor_days', '电机在线(天)'], ['motor_status', '电机状态'],
  ['motor_hist', '电机历史上线'], ['motor_entity', '电机实物编码'],
  ['motor_creator', '上机人'],
  ['roll_code', '辊道编码'], ['roll_upload', '辊道上线日期'],
  ['roll_days', '辊道在线(天)'], ['roll_status', '辊道状态'],
  ['roll_hist', '辊道历史上线'], ['roll_entity', '辊道实物编码'],
  ['roll_creator', '辊道上机人'], ['motor_ratio', '电机使用率(%)'],
  ['roll_ratio', '辊道使用率(%)'], ['mileage', '辊道运行里程'],
  ['alarm_count', '累计报警'], ['last_alarm', '最新报警'],
]

function loadEhmLocalCache() {
  try {
    const p = path.join(__dirname, 'roller_status_cache.json')
    if (fs.existsSync(p)) {
      const d = JSON.parse(fs.readFileSync(p, 'utf-8'))
      // Support old array format
      if (Array.isArray(d)) {
        return { rows: d.map(r => ({ line: DEFAULT_LINE, ...r })), meta: { updated_at: 'cached', roll_cycle: ROLL_CYCLE_FALLBACK, motor_cycle: MOTOR_CYCLE }, histIndex: {}, byEntity: {} }
      }
      if (d.rows) return { ...d, rows: d.rows.map(r => ({ line: DEFAULT_LINE, ...r })), byEntity: d.byEntity || {} }
    }
  } catch (e) { console.log('[EHM] cache load err:', e.message) }
  return null
}

let _ehmRefreshPromise = null
let _ehmLastFail = 0
const EHM_FAIL_BACKOFF = 5 * 60 * 1000

async function refreshEhmData() {
  try {
    console.log('[EHM] Fetching rollers (matNameSpec=层冷辊道)...')
    const rollsLc = await ehmFetchAll({ matNameSpec: '层冷辊道' })
    console.log('[EHM] Fetching 4/5#ESP rollers (matNameSpec=层冷输送辊)...')
    const rollsConv = await ehmFetchAll({ matNameSpec: '层冷输送辊' })
    console.log('[EHM] Fetching 2150 rollers (matNameSpec=输出辊道)...')
    const rollsOut = await ehmFetchAll({ matNameSpec: '输出辊道' })
    const rollsRaw = [...rollsLc, ...rollsConv, ...rollsOut]
    console.log('[EHM] Fetching motors (matCode=29106040030014)...')
    const motorsRaw = await ehmFetchAll({ matCode: '29106040030014' })
    console.log('[EHM] Querying alarm stats...')
    const alarmStats = await getAlarmStatsByRoller()
    const result = processEhm(rollsRaw, motorsRaw, alarmStats)
    _ehm = { ts: Date.now(), ...result, error: null }
    _ehmLastFail = 0
    try {
      const p = path.join(__dirname, 'roller_status_cache.json')
      fs.writeFileSync(p, JSON.stringify({ rows: _ehm.rows, meta: _ehm.meta, histIndex: _ehm.histIndex, byEntity: _ehm.byEntity }), 'utf-8')
    } catch (e) { console.log('[EHM] cache save err:', e.message) }
    // 每次 EHM 刷新后同步编码到映射表（不阻断主流程）
    syncRsMapCodes().catch(e => console.log('[编码映射] 同步失败:', e.message))
  } catch (e) {
    console.log('[EHM] build err:', e.message)
    _ehmLastFail = Date.now()
    _ehm.error = e.message
    if (!_ehm.rows.length) {
      const cached = loadEhmLocalCache()
      if (cached) { _ehm = { ts: Date.now(), ...cached, error: `API失败,使用缓存` }; return _ehm }
      throw e
    }
  }
  return _ehm
}

// 单飞：并发请求共享同一次全量拉取，避免重复打 EHM 触发限流
function refreshEhmSingleFlight() {
  if (!_ehmRefreshPromise) {
    _ehmRefreshPromise = refreshEhmData().finally(() => { _ehmRefreshPromise = null })
  }
  return _ehmRefreshPromise
}

async function getEhmData(force = false) {
  const now = Date.now()
  if (!force && _ehm.rows.length && (now - _ehm.ts) < EHM_CACHE_TTL) return _ehm
  if (!force && _ehm.rows.length) {
    // stale-while-revalidate：有旧数据立即返回，后台静默刷新，用户不再等待全量拉取
    if (now - _ehmLastFail > EHM_FAIL_BACKOFF) refreshEhmSingleFlight().catch(() => {})
    return _ehm
  }
  return refreshEhmSingleFlight()
}

// 启动预热：先加载本地缓存保证页面秒开，再后台拉取最新数据
const _startupCache = loadEhmLocalCache()
if (_startupCache) {
  _ehm = {
    ts: 0,
    rows: _startupCache.rows,
    meta: _startupCache.meta || {},
    histIndex: _startupCache.histIndex || {},
    byEntity: _startupCache.byEntity || {},
    error: null,
  }
  try { _ehm.ts = fs.statSync(path.join(__dirname, 'roller_status_cache.json')).mtimeMs } catch { /* 保留 ts=0 */ }
  console.log(`[EHM] 启动预热: 本地缓存 ${_ehm.rows.length} 行`)
}
refreshEhmSingleFlight().catch(() => {})
setInterval(() => { refreshEhmSingleFlight().catch(() => {}) }, EHM_CACHE_TTL)
// 启动兜底：若 EHM API 不可达，用本地缓存行同步编码入表（等待 initDatabase 建表完成）
setTimeout(() => { syncRsMapCodes().catch(() => {}) }, 20000)

function buildOverview(data, group, statusF, kw, sort, order, line = null) {
  const { rows, meta, histIndex } = data
  const lineRows = line && line !== 'all' ? rows.filter(r => (r.line || DEFAULT_LINE) === line) : rows
  const groups = [...new Set(lineRows.map(r => r.grp))].sort((a, b) => (parseInt(a.slice(1)) || 0) - (parseInt(b.slice(1)) || 0) || a.localeCompare(b))
  const filtered = filterRows(lineRows, group, statusF, kw)
  const sorted = sortRows(filtered, sort, order)
  // 选中单产线时，meta 展示该产线的基准/无电机信息
  const lm = line && line !== 'all' && meta.line_meta ? meta.line_meta[line] : null
  const viewMeta = lm ? {
    ...meta,
    roll_total: lm.roll_total,
    motor_total: lm.motor_total,
    roll_cycle: lm.roll_cycle,
    roll_cycle_src: lm.roll_cycle_src,
    no_motor: lm.no_motor,
  } : meta
  return {
    meta: viewMeta,
    cache: { cached: !!data.rows.length, age_seconds: Math.floor((Date.now() - data.ts) / 1000), ttl: EHM_CACHE_TTL / 1000, last_error: data.error },
    groups: { list: groups, count: Object.fromEntries(groups.map(g => [g, lineRows.filter(r => r.grp === g).length])) },
    stats_all: calcStats(lineRows),
    stats: calcStats(sorted),
    total: sorted.length,
    rows: sorted,
  }
}

function csvEscape(val) {
  if (val == null) return ''
  const s = String(val)
  return s.includes(',') || s.includes('"') || s.includes('\n') ? `"${s.replace(/"/g, '""')}"` : s
}

// ==================== 辊道状态编码映射（roller_status_map）====================

let _rsMap = null
let _rsMapTs = 0
const RS_MAP_TTL = 60 * 1000

// 加载映射表 → { 'line|grp|seq': {instance_name, attr_id, roll_code, motor_code, description} }
async function getRollerStatusMap(force = false) {
  const now = Date.now()
  if (!force && _rsMap && (now - _rsMapTs) < RS_MAP_TTL) return _rsMap
  const connection = await pool.getConnection()
  try {
    const [rows] = await connection.execute(
      'SELECT id, line, grp, seq, instance_name, attr_id, roll_code, motor_code, description, updated_at FROM roller_status_map'
    )
    _rsMap = {}
    for (const r of rows) {
      _rsMap[`${r.line}|${r.grp}|${r.seq}`] = {
        id: r.id, line: r.line, grp: r.grp, seq: r.seq,
        instance_name: r.instance_name, attr_id: r.attr_id,
        roll_code: r.roll_code, motor_code: r.motor_code,
        description: r.description, updated_at: r.updated_at,
      }
    }
    _rsMapTs = now
    return _rsMap
  } finally {
    connection.release()
  }
}

function invalidateRsMapCache() { _rsMap = null }

// 将 EHM 已有的辊道/电机编码同步写入 roller_status_map：
//   缺失行自动补建；roll_code/motor_code 仅在 NULL 时填充（COALESCE 不覆盖人工编辑）
async function syncRsMapCodes() {
  const rows = _ehm.rows || []
  if (!rows.length) return
  const connection = await pool.getConnection()
  try {
    let inserted = 0, filled = 0
    for (const r of rows) {
      if (!r.line || !r.grp || r.seq == null) continue
      const [res] = await connection.execute(
        `INSERT INTO roller_status_map (line, grp, seq, roll_code, motor_code)
         VALUES (?, ?, ?, ?, ?)
         ON DUPLICATE KEY UPDATE
           roll_code = COALESCE(roll_code, VALUES(roll_code)),
           motor_code = COALESCE(motor_code, VALUES(motor_code))`,
        [r.line, r.grp, r.seq, r.roll_code || null, r.motor_code || null]
      )
      if (res.affectedRows === 1) inserted++
      else if (res.affectedRows === 2) filled++
    }
    if (inserted || filled) {
      invalidateRsMapCache()
      console.log(`[编码映射] 同步EHM编码: 新增${inserted}行, 填充编码${filled}行`)
    }
  } finally {
    connection.release()
  }
}

// 从数据库点表 meter_ledger 派生默认映射（保持现有 GROUP_SIZES 对应关系不变）
// 实测 EHM seq 为全局连续编号：G1=1~48, G2=49~94, G3=95~140，即 seq == LcRt 号
// 2150: R2150G{g}-{r}M{m} → G{g}/{r}（辊道级）
function deriveLedgerMap(ledger) {
  const derived = {}
  const groupOrder = Object.keys(GROUP_SIZES)
  for (const item of ledger || []) {
    const name = item.instance_name || ''
    const m = name.match(/^LcRt(\d+)$/i)
    if (m) {
      const idx = parseInt(m[1])
      let offset = 0
      for (const grp of groupOrder) {
        const size = GROUP_SIZES[grp]
        if (idx <= offset + size) {
          // EHM 的 seq 就是全局号 LcRt{idx}（G2 从 49 起），非组内序号
          const key = `1#ESP|${grp}|${idx}`
          if (!derived[key]) derived[key] = { instance_name: name, attr_id: item.attr_id || null }
          break
        }
        offset += size
      }
      continue
    }
    const m2 = name.match(/^R2150G(\d+)-(\d+)M\d+$/)
    if (m2) {
      const key = `2150|G${m2[1]}|${m2[2]}`
      if (!derived[key]) derived[key] = { instance_name: `R2150G${m2[1]}-${m2[2]}`, attr_id: null }
    }
  }
  return derived
}

// 映射行校验
function validateRsMapRow(body) {
  const errors = []
  const line = String(body.line || '').trim()
  const grp = String(body.grp || '').trim()
  const seq = parseInt(body.seq)
  if (!line || line.length > 16) errors.push('产线(line)必填，如 1#ESP/2150')
  if (!grp || grp.length > 8) errors.push('组(grp)必填，如 G1')
  if (!Number.isInteger(seq) || seq < 1 || seq > 999) errors.push('辊道序号(seq)必须为 1~999 整数')
  const instance_name = String(body.instance_name || '').trim()
  const attr_id = String(body.attr_id || '').trim()
  if (instance_name.length > 64) errors.push('台账设备名不超过 64 字符')
  if (attr_id && !/^\d+$/.test(attr_id)) errors.push('attr_id 必须为纯数字')
  const description = String(body.description || '').trim()
  if (description.length > 255) errors.push('描述不超过 255 字符')
  return { errors, row: { line, grp, seq, instance_name, attr_id, roll_code: String(body.roll_code || '').trim(), motor_code: String(body.motor_code || '').trim(), description } }
}

// API: 获取所有映射记录（支持 line 筛选）
app.get('/api/roller-status/map', async (req, res) => {
  try {
    const map = await getRollerStatusMap(true)
    let rows = Object.values(map)
    if (req.query.line) rows = rows.filter(r => r.line === req.query.line)
    rows.sort((a, b) => a.line.localeCompare(b.line) || (parseInt(a.grp.slice(1)) || 0) - (parseInt(b.grp.slice(1)) || 0) || a.seq - b.seq)
    res.json({ code: 0, message: 'success', data: rows })
  } catch (error) {
    console.error('查询编码映射失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: [] })
  }
})

// API: 新增映射
app.post('/api/roller-status/map', async (req, res) => {
  try {
    const { errors, row } = validateRsMapRow(req.body || {})
    if (errors.length) return res.status(400).json({ code: 400, message: errors.join('；'), data: null })
    const connection = await pool.getConnection()
    try {
      await connection.execute(
        `INSERT INTO roller_status_map (line, grp, seq, instance_name, attr_id, roll_code, motor_code, description)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
        [row.line, row.grp, row.seq, row.instance_name || null, row.attr_id || null,
         row.roll_code || null, row.motor_code || null, row.description || null]
      )
      invalidateRsMapCache()
      res.json({ code: 0, message: '新增成功', data: row })
    } catch (e) {
      if (String(e.message).includes('Duplicate')) {
        return res.status(400).json({ code: 400, message: `该产线+组+序号已存在(${row.line} ${row.grp}/${row.seq})，请直接编辑`, data: null })
      }
      throw e
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('新增编码映射失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 修改映射
app.put('/api/roller-status/map/:id', async (req, res) => {
  try {
    const id = parseInt(req.params.id)
    if (!Number.isInteger(id)) return res.status(400).json({ code: 400, message: '无效的映射 ID', data: null })
    const { errors, row } = validateRsMapRow(req.body || {})
    if (errors.length) return res.status(400).json({ code: 400, message: errors.join('；'), data: null })
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        `UPDATE roller_status_map SET line=?, grp=?, seq=?, instance_name=?, attr_id=?, roll_code=?, motor_code=?, description=? WHERE id=?`,
        [row.line, row.grp, row.seq, row.instance_name || null, row.attr_id || null,
         row.roll_code || null, row.motor_code || null, row.description || null, id]
      )
      if (result.affectedRows === 0) return res.status(404).json({ code: 404, message: '映射记录不存在', data: null })
      invalidateRsMapCache()
      res.json({ code: 0, message: '修改成功', data: { id, ...row } })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('修改编码映射失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 删除映射
app.delete('/api/roller-status/map/:id', async (req, res) => {
  try {
    const id = parseInt(req.params.id)
    if (!Number.isInteger(id)) return res.status(400).json({ code: 400, message: '无效的映射 ID', data: null })
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute('DELETE FROM roller_status_map WHERE id = ?', [id])
      if (result.affectedRows === 0) return res.status(404).json({ code: 404, message: '映射记录不存在', data: null })
      invalidateRsMapCache()
      res.json({ code: 0, message: '删除成功', data: { id } })
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('删除编码映射失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 批量导入映射（按 line+grp+seq 判重，mode=skip/overwrite）
app.post('/api/roller-status/map/bulk', async (req, res) => {
  try {
    const { rows, mode } = req.body || {}
    if (!Array.isArray(rows) || rows.length === 0) {
      return res.status(400).json({ code: 400, message: 'rows 必须为非空数组', data: null })
    }
    if (rows.length > 2000) return res.status(400).json({ code: 400, message: '单次导入不超过 2000 行', data: null })
    const importMode = mode === 'overwrite' ? 'overwrite' : 'skip'
    const map = await getRollerStatusMap(true)
    let inserted = 0, updated = 0, skipped = 0
    const errors = []
    const connection = await pool.getConnection()
    try {
      for (let i = 0; i < rows.length; i++) {
        const { errors: rowErrors, row } = validateRsMapRow(rows[i] || {})
        if (rowErrors.length) { errors.push(`第 ${i + 1} 行: ${rowErrors.join('；')}`); continue }
        const key = `${row.line}|${row.grp}|${row.seq}`
        const hit = map[key]
        if (hit) {
          if (importMode === 'skip') { skipped++; continue }
          await connection.execute(
            `UPDATE roller_status_map SET instance_name=?, attr_id=?, roll_code=?, motor_code=?, description=? WHERE id=?`,
            [row.instance_name || null, row.attr_id || null, row.roll_code || null, row.motor_code || null, row.description || null, hit.id]
          )
          updated++
        } else {
          await connection.execute(
            `INSERT INTO roller_status_map (line, grp, seq, instance_name, attr_id, roll_code, motor_code, description)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
            [row.line, row.grp, row.seq, row.instance_name || null, row.attr_id || null,
             row.roll_code || null, row.motor_code || null, row.description || null]
          )
          inserted++
        }
      }
    } finally {
      connection.release()
    }
    if (inserted || updated) invalidateRsMapCache()
    console.log(`[编码映射] 批量导入 mode=${importMode} 新增${inserted} 覆盖${updated} 跳过${skipped} 失败${errors.length}`)
    res.json({
      code: 0, message: '导入完成',
      data: { mode: importMode, inserted, updated, skipped, failed: errors.length, errors: errors.slice(0, 50) },
    })
  } catch (error) {
    console.error('批量导入编码映射失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// GET /api/roller-status → overview（合并 DB 映射：DB 优先，EHM 兜底）
app.get('/api/roller-status', async (req, res) => {
  try {
    const data = await getEhmData()
    const { group, status: sf, kw, sort, order, line } = req.query
    const ov = buildOverview(data, group || 'all', sf || 'all', kw || null, sort || 'seq', order || 'asc', line || null)
    // 合并编码映射：手工表(roller_status_map)优先 → 点表(meter_ledger)派生兜底 → EHM 原始值
    try {
      const map = await getRollerStatusMap()
      const derived = deriveLedgerMap(await getRollerData())
      if (ov.rows) {
        for (const r of ov.rows) {
          const key = `${r.line}|${r.grp}|${r.seq}`
          const m = map[key]
          if (m) {
            r.map_id = m.id
            r.instance_name = m.instance_name || derived[key]?.instance_name || null
            r.attr_id = m.attr_id || derived[key]?.attr_id || null
            r.map_description = m.description || null
            if (m.roll_code) r.roll_code = m.roll_code
            if (m.motor_code) r.motor_code = m.motor_code
          } else if (derived[key]) {
            r.instance_name = derived[key].instance_name
            r.attr_id = derived[key].attr_id
          }
        }
      }
    } catch (e) {
      console.error('[警告] 编码映射合并失败(不影响主数据):', e.message)
    }
    res.json({ code: 0, message: 'success', data: ov })
  } catch (error) {
    console.error('辊道状态查询失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: {} })
  }
})

// POST /api/roller-status/refresh
app.post('/api/roller-status/refresh', async (req, res) => {
  try {
    const data = await getEhmData(true)
    res.json({ code: 0, message: 'success', data: { total: data.rows.length, meta: data.meta } })
  } catch (error) {
    res.status(502).json({ code: 502, message: error.message, data: {} })
  }
})

// GET /api/roller-status/history/:code?by=entity|node
app.get('/api/roller-status/history/:code', async (req, res) => {
  try {
    const data = await getEhmData()
    const { code } = req.params
    const by = req.query.by || 'node'
    let recs = []
    if (by === 'entity') {
      // Lookup by entityCode (single physical device)
      const rec = (data.byEntity || {})[code]
      if (rec) recs = [rec]
    } else {
      // Lookup by nodeCode (all devices at this position)
      recs = (data.histIndex || {})[code] || []
    }
    if (!recs.length) return res.status(404).json({ code: 404, message: `未找到 ${code} 的历史记录`, data: {} })
    res.json({ code: 0, message: 'success', data: { node_code: code, count: recs.length, records: recs } })
  } catch (error) {
    res.status(500).json({ code: 500, message: error.message, data: {} })
  }
})

// GET /api/roller-status/export.csv
app.get('/api/roller-status/export.csv', async (req, res) => {
  try {
    const data = await getEhmData()
    const { group, status: sf, sort, order, line } = req.query
    const filtered = filterRows(data.rows, group || 'all', sf || 'all', null, line || null)
    const sorted = sortRows(filtered, sort || 'seq', order || 'asc')
    const header = CSV_COLS.map(c => c[1]).join(',')
    const body = sorted.map(r => CSV_COLS.map(c => csvEscape(r[c[0]])).join(',')).join('\n')
    res.setHeader('Content-Type', 'text/csv; charset=utf-8')
    res.setHeader('Content-Disposition', 'attachment; filename="roll_monitor.csv"')
    res.send('\ufeff' + header + '\n' + body)
  } catch (error) {
    res.status(500).json({ code: 500, message: error.message, data: {} })
  }
})

// ==================== 月度报告管理 ====================

// 查找报告目录
function getReportsDir() {
  const candidates = [
    path.join(__dirname, '..', '..', 'reports'),
    path.join(__dirname, '..', 'reports'),
    '/opt/esp-roller-monitor/reports',
  ]
  for (const dir of candidates) {
    if (fs.existsSync(dir)) return dir
  }
  // 默认创建项目根目录下的 reports
  const fallback = path.join(__dirname, '..', '..', 'reports')
  fs.mkdirSync(fallback, { recursive: true })
  return fallback
}

// 验证文件名安全（防止路径穿越）
function isSafeFilename(name) {
  if (!name || name.includes('..') || name.includes('/') || name.includes('\\')) return false
  return /\.(docx|md)$/.test(name)
}

// GET /api/reports — 报告列表
app.get('/api/reports', (req, res) => {
  try {
    const dir = getReportsDir()
    const files = fs.readdirSync(dir)
    // 按月份分组（docx 和 md 配对）
    const monthMap = {}
    for (const f of files) {
      // 匹配 DOCX: 日照1#ESP层冷辊道电机电流分析月度报告2026年08月.docx 或带时间戳的
      const docxMatch = f.match(/(\d{4})年(\d{2})月(?:_(\d+_\d+))?\.docx$/)
      // 匹配 MD: 月度报告_2026_08.md
      const mdMatch = f.match(/月度报告_(\d{4})_(\d{2})\.md$/)
      if (docxMatch) {
        const key = `${docxMatch[1]}-${docxMatch[2]}`
        if (!monthMap[key]) monthMap[key] = { month: key, docx: null, md: null }
        monthMap[key].docx = f
      } else if (mdMatch) {
        const key = `${mdMatch[1]}-${mdMatch[2]}`
        if (!monthMap[key]) monthMap[key] = { month: key, docx: null, md: null }
        monthMap[key].md = f
      }
    }
    const reports = Object.values(monthMap).map(r => {
      const stat = r.docx ? fs.statSync(path.join(dir, r.docx)) : (r.md ? fs.statSync(path.join(dir, r.md)) : null)
      return {
        month: r.month,
        filename: r.docx || r.md || '',
        mdFilename: r.md || null,
        size: stat ? stat.size : 0,
        hasDocx: !!r.docx,
        hasMd: !!r.md,
        createdAt: stat ? stat.mtime.toISOString() : null,
      }
    }).sort((a, b) => b.month.localeCompare(a.month))
    res.json({ code: 0, message: 'success', data: reports })
  } catch (error) {
    console.error('获取报告列表失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: [] })
  }
})

// GET /api/reports/:filename/download — 下载 DOCX
app.get('/api/reports/:filename/download', (req, res) => {
  try {
    const { filename } = req.params
    if (!isSafeFilename(filename)) {
      return res.status(400).json({ code: 400, message: '无效文件名', data: null })
    }
    const dir = getReportsDir()
    const filePath = path.join(dir, filename)
    if (!fs.existsSync(filePath)) {
      return res.status(404).json({ code: 404, message: '文件不存在', data: null })
    }
    const encodedName = encodeURIComponent(filename)
    res.setHeader('Content-Disposition', `attachment; filename*=UTF-8''${encodedName}`)
    res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    fs.createReadStream(filePath).pipe(res)
  } catch (error) {
    console.error('下载报告失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// GET /api/reports/:filename/preview — 预览（返回 MD 内容）
app.get('/api/reports/:filename/preview', (req, res) => {
  try {
    const { filename } = req.params
    if (!isSafeFilename(filename)) {
      return res.status(400).json({ code: 400, message: '无效文件名', data: null })
    }
    const dir = getReportsDir()
    // 如果是 docx 文件名，找对应的 md
    let mdPath
    const docxMatch = filename.match(/(\d{4})年(\d{2})月/)
    if (docxMatch) {
      const mdFile = `月度报告_${docxMatch[1]}_${docxMatch[2]}.md`
      mdPath = path.join(dir, mdFile)
    } else {
      mdPath = path.join(dir, filename)
    }
    if (!fs.existsSync(mdPath)) {
      return res.json({ code: 0, message: '预览文件不存在', data: { content: '', available: false } })
    }
    const content = fs.readFileSync(mdPath, 'utf-8')
    res.json({ code: 0, message: 'success', data: { content, available: true } })
  } catch (error) {
    console.error('预览报告失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// POST /api/reports/generate — 手动触发生成
let _reportGenPid = null
app.post('/api/reports/generate', (req, res) => {
  try {
    const { month } = req.body || {}
    // 检查是否有正在运行的进程
    if (_reportGenPid) {
      try {
        process.kill(_reportGenPid, 0) // 检查进程是否存在
        return res.status(409).json({ code: 409, message: '已有报告生成任务正在运行', data: { pid: _reportGenPid } })
      } catch {
        _reportGenPid = null // 进程已结束
      }
    }
    const scriptDir = path.join(__dirname, '..', '..')
    const scriptPath = path.join(scriptDir, 'generate_monthly_report.py')
    if (!fs.existsSync(scriptPath)) {
      return res.status(404).json({ code: 404, message: '报告生成脚本不存在', data: null })
    }
    const args = ['generate_monthly_report.py', '--output', 'docx']
    if (month) args.push('--month', month)
    const child = spawn('python', args, {
      cwd: scriptDir,
      stdio: ['ignore', 'pipe', 'pipe'],
      detached: false,
    })
    _reportGenPid = child.pid
    let output = ''
    child.stdout.on('data', d => { output += d.toString() })
    child.stderr.on('data', d => { output += d.toString() })
    child.on('close', (code) => {
      _reportGenPid = null
      console.log(`[报告生成] 进程退出, code=${code}`)
    })
    res.json({ code: 0, message: '报告生成任务已启动', data: { pid: child.pid, month: month || '上月' } })
  } catch (error) {
    console.error('触发报告生成失败:', error.message)
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

const PORT = Number(process.env.PORT) || 8080
app.listen(PORT, () => {
  console.log(`ESP层冷辊道数据API服务已启动，端口: ${PORT}`)
  console.log(`API地址: http://localhost:${PORT}/api`)
  // 预加载 EHM 辊道状态数据
  getEhmData().then(() => {
    console.log(`[EHM] 预加载完成，${_ehm.rows.length} 条辊道状态数据已就绪`)
  }).catch(e => {
    console.log(`[EHM] 预加载失败: ${e.message}`)
  })
})
