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
    } finally {
      connection.release()
    }
  } catch (error) {
    console.error('[警告] 初始化数据库失败:', error.message)
  }
}

// 启动时初始化数据库
initDatabase()

// 读取 CSV 文件并解析
function readCsv(filePath) {
  const content = fs.readFileSync(filePath, 'utf-8')
  const lines = content.trim().split('\n')
  const headers = lines[0].split(',').map(h => h.trim())
  
  const data = []
  for (let i = 1; i < lines.length; i++) {
    const values = lines[i].split(',')
    const row = {}
    for (let j = 0; j < headers.length; j++) {
      row[headers[j]] = values[j]?.trim() || ''
    }
    data.push(row)
  }
  return data
}

// 缓存辊道数据
let rollerData = null
function getRollerData() {
  if (!rollerData) {
    const csvPath = path.join(__dirname, 'meter_ledger.csv')
    rollerData = readCsv(csvPath)
  }
  return rollerData
}

// 按工段分组获取辊道信息
function getRollersByGroup() {
  const data = getRollerData()
  const groups = {}
  
  data.forEach(item => {
    const groupName = item.GDMC || '其他'
    // 过滤掉 ZS 组（转速点位，GDMC 包含 ZS）
    if (groupName.includes('ZS')) {
      return
    }
    if (!groups[groupName]) {
      groups[groupName] = []
    }
    groups[groupName].push({
      id: parseInt(item.id),
      instance_name: item.instance_name,
      attr_id: parseInt(item.attr_id),
      group: groupName,
    })
  })
  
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

// 从外部 API 批量获取实时电流数据（单次请求）
async function fetchCurrentDataFromApi() {
  // 检查缓存是否有效
  const now = Date.now()
  if (currentDataCache && (now - currentDataCacheTime) < CACHE_TTL_MS) {
    console.log(`[INFO] 使用缓存的电流数据，缓存时间: ${new Date(currentDataCacheTime).toLocaleString()}`)
    return currentDataCache
  }
  
  const data = getRollerData()
  const validItems = data.filter(item => !(item.GDMC && item.GDMC.includes('ZS')))
  const attrIds = validItems.map(item => parseInt(item.attr_id)).filter(Boolean)
  
  console.log(`[INFO] 正在从外部 API 批量获取 ${attrIds.length} 个点位的最新电流数据...`)
  
  const currentMap = {}
  try {
    const response = await fetch(API_URL_BATCH, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ attrId: attrIds }),
    })
    
    if (!response.ok) {
      console.error(`[ERROR] 批量电流API请求失败: ${response.status}`)
    } else {
      const result = await response.json()
      if (String(result.code) === '0') {
        const batchData = result.data || {}
        for (const [attrIdStr, pointData] of Object.entries(batchData)) {
          if (pointData && pointData.value !== null && pointData.value !== undefined) {
            currentMap[attrIdStr] = parseFloat(pointData.value)
          }
        }
      } else {
        console.error(`[ERROR] 批量电流API错误: ${result.message}`)
      }
    }
  } catch (e) {
    console.error(`[ERROR] 批量电流API异常: ${e.message}`)
  }
  
  console.log(`[INFO] API 数据获取成功，共 ${Object.keys(currentMap).length} 条`)
  const result = { currentMap, timestamp: new Date().toISOString() }
  
  currentDataCache = result
  currentDataCacheTime = now
  
  return result
}

// 获取电流数据（优先从外部 API，失败则返回 null）
async function getCurrentData() {
  const data = getRollerData()
  const apiResult = await fetchCurrentDataFromApi()
  const currentMap = apiResult.currentMap || {}
  const apiTimestamp = apiResult.timestamp || new Date().toISOString()
  const currentData = {}
  
  data.forEach(item => {
    const attrId = parseInt(item.attr_id)
    // 过滤掉 ZS 组（GDMC 包含 ZS 的均为转速点位）
    if (item.GDMC && item.GDMC.includes('ZS')) {
      return
    }
    const current = currentMap[attrId]
    
    currentData[item.attr_id] = {
      id: parseInt(item.id),
      instance_name: item.instance_name,
      attr_id: attrId,
      current: current !== undefined ? current : null, // 无数据时返回 null
      group: item.GDMC,
      timestamp: apiTimestamp,
    }
  })
  
  return currentData
}

// 获取转速数据（组级）
async function fetchSpeedDataFromApi() {
  // 检查缓存是否有效
  const now = Date.now()
  if (speedDataCache && (now - speedDataCacheTime) < CACHE_TTL_MS) {
    console.log(`[INFO] 使用缓存的转速数据，缓存时间: ${new Date(speedDataCacheTime).toLocaleString()}`)
    return speedDataCache
  }
  
  const data = getRollerData()
  // 筛选转速点位（GDMC以ZS结尾）
  const speedItems = data.filter(item => item.GDMC && item.GDMC.endsWith('ZS') && item.attr_id)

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
app.get('/api/rollers', (req, res) => {
  try {
    const groups = getRollersByGroup()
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
    const currentData = await getCurrentData()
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
    const speedData = await fetchSpeedDataFromApi()
    res.json({
      code: 0,
      message: 'success',
      data: speedData,
    })
  } catch (error) {
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 获取指定组的电流数据
app.get('/api/current/:group', async (req, res) => {
  try {
    const group = req.params.group
    const currentData = await getCurrentData()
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

// API: 获取设备统计
app.get('/api/stats/equipment', async (req, res) => {
  try {
    const groups = getRollersByGroup()
    // 过滤掉转速组（组名包含 ZS）
    const filteredGroups = Object.fromEntries(
      Object.entries(groups).filter(([name]) => !name.includes('ZS'))
    )
    const groupNames = Object.keys(filteredGroups)
    const data = getRollerData()
    const apiResult = await fetchCurrentDataFromApi()
    const currentMap = apiResult.currentMap || {}
    
    const nonZsData = data.filter(item => !(item.GDMC && item.GDMC.includes('ZS')))
    
    let faultRollers = 0
    const THRESHOLD = 6.0
    
    nonZsData.forEach(item => {
      const attrId = parseInt(item.attr_id)
      const current = currentMap[attrId]
      if (current !== undefined && current > THRESHOLD) {
        faultRollers++
      }
    })
    
    // 统计故障组（只统计非转速组）
    let faultGroups = 0
    for (const [groupName, rollers] of Object.entries(filteredGroups)) {
      let hasFault = false
      for (const roller of rollers) {
        const current = currentMap[roller.attr_id]
        if (current !== undefined && current > THRESHOLD) {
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
        totalRollers: nonZsData.length,
        faultRollers,
        normalRollers: nonZsData.length - faultRollers,
      },
    })
  } catch (error) {
    res.status(500).json({ code: 500, message: error.message, data: null })
  }
})

// API: 获取报警统计
app.get('/api/stats/alarm', async (req, res) => {
  try {
    const { period = 'month' } = req.query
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
      const alertTypes = ['跳闸报警', '严重跳闸报警', '卡阻报警']
      const result = {}
      
      for (const type of alertTypes) {
        const [pendingRows] = await connection.execute(
          `SELECT COUNT(*) as count FROM roller_alerts WHERE alert_type = ? AND status = 'unconfirmed' AND alert_time >= ${timeSql}`,
          [type]
        )
        const [processedRows] = await connection.execute(
          `SELECT COUNT(*) as count FROM roller_alerts WHERE alert_type = ? AND status = 'confirmed' AND alert_time >= ${timeSql}`,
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
          total: result['跳闸报警'].pending + result['跳闸报警'].processed +
                 result['严重跳闸报警'].pending + result['严重跳闸报警'].processed +
                 result['卡阻报警'].pending + result['卡阻报警'].processed,
          pending: result['跳闸报警'].pending + result['严重跳闸报警'].pending + result['卡阻报警'].pending,
          processed: result['跳闸报警'].processed + result['严重跳闸报警'].processed + result['卡阻报警'].processed,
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
    const { period = 'day' } = req.query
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
                SUM(CASE WHEN alert_type = '卡阻预警' THEN 1 ELSE 0 END) as warn_count
         FROM roller_alerts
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

// API: 获取更换统计（基于 EHM 上下机数据）
app.get('/api/stats/replace', async (req, res) => {
  try {
    const data = await getEhmData()
    const rows = data.rows || []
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

// API: 获取报警记录（从数据库读取 roller_alerts 表，支持按状态筛选）
app.get('/api/alarms', async (req, res) => {
  try {
    const { status, startTime, endTime } = req.query
    const connection = await pool.getConnection()
    try {
      let query = `SELECT id, instance_name, alert_type, alert_time, start_time, end_time, duration, description, status
         FROM roller_alerts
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
          attrId: null,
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
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        `UPDATE roller_alerts SET status = 'confirmed' WHERE id = ?`,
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
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        `UPDATE roller_alerts SET status = 'confirmed' 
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

// API: 删除单条报警
app.delete('/api/alarms/:id', async (req, res) => {
  try {
    const { id } = req.params
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        `DELETE FROM roller_alerts WHERE id = ?`,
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

// API: 清空已确认报警
app.delete('/api/alarms/clear-confirmed', async (req, res) => {
  try {
    const connection = await pool.getConnection()
    try {
      const [result] = await connection.execute(
        `DELETE FROM roller_alerts WHERE status = 'confirmed'`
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

// 辊道分组大小（用于 instance_name ↔ grp/seq 映射）
const GROUP_SIZES = { G1: 48, G2: 46, G3: 46 }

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

function inScope(row) {
  const p = row.nodePath || ''
  return p && PATH_KW.every(k => p.includes(k))
}

function num(row, name) {
  const v = row[name]
  if (v == null || v === '') return 0
  const n = parseFloat(v)
  return isNaN(n) ? 0 : n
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
      // 映射 instance_name (LcRt1~140) → grp/seq
      const groupOrder = Object.keys(GROUP_SIZES)
      for (const row of rows) {
        const name = row.instance_name || ''
        const match = name.match(/^LcRt(\d+)$/i)
        if (!match) continue
        const idx = parseInt(match[1])
        // 计算所属组和序号
        let offset = 0
        for (const grp of groupOrder) {
          const size = GROUP_SIZES[grp]
          if (idx <= offset + size) {
            const seq = idx - offset
            stats[`${grp}/${seq}`] = {
              count: row.cnt,
              last_time: row.last_time ? new Date(row.last_time).toISOString().slice(0, 19).replace('T', ' ') : null,
            }
            break
          }
          offset += size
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

  // Roller baseline: median of actualReplaceCyc from downloaded items
  const actuals = rollsRaw
    .filter(r => r.isDownload === 1 || r.isDownload === '1')
    .map(r => num(r, 'actualReplaceCyc'))
  const rollCycle = Math.round(median(actuals) * 10) / 10 || ROLL_CYCLE_FALLBACK
  const rollCycleSrc = rollCycle !== ROLL_CYCLE_FALLBACK
    ? `实际更换周期中位数(${actuals.filter(v => v > 0).length} 件样本)` : '兜底值'

  // Process rollers: 6 path segments
  const rolls = {}; let rollDup = 0
  for (const r of rollsRaw) {
    if (!inScope(r)) continue
    const seg = (r.nodePath || '').split('/')
    if (seg.length !== 6 || !/^\d+$/.test(seg[5])) continue
    const key = `${seg[4]}/${seg[5]}`
    if (rolls[key]) {
      rollDup++
      if (num(r, 'onlineDuration') <= num(rolls[key], 'onlineDuration')) continue
    }
    rolls[key] = r
  }

  // Process motors: 7 segments, online only
  const motors = {}; let motorDup = 0
  for (const r of motorsRaw) {
    if (r.isDownload !== 0 && r.isDownload !== '0') continue
    if (!inScope(r)) continue
    const seg = (r.nodePath || '').split('/')
    if (seg.length !== 7 || !/^\d+$/.test(seg[5])) continue
    const key = `${seg[4]}/${seg[5]}`
    if (motors[key]) {
      motorDup++
      if (num(r, 'onlineDuration') <= num(motors[key], 'onlineDuration')) continue
    }
    motors[key] = r
  }

  const rows = []
  const noMotor = []
  for (const key of Object.keys(rolls).sort((a, b) => {
    const [ag, an] = a.split('/'); const [bg, bn] = b.split('/')
    return ag.localeCompare(bg) || parseInt(an) - parseInt(bn)
  })) {
    const [grp, seqStr] = key.split('/')
    const seq = parseInt(seqStr)
    const roll = rolls[key], motor = motors[key]
    const rc = roll.nodeCode || ''
    const rd = Math.round(num(roll, 'onlineDuration') * 10) / 10
    const [rs, rr] = status(rd, rollCycle)
    const mc = motor ? (motor.nodeCode || '') : null
    const md = motor ? Math.round(num(motor, 'onlineDuration') * 10) / 10 : null
    const [ms, mr] = motor ? status(md, MOTOR_CYCLE) : [null, null]
    if (!motor) noMotor.push(`${grp}/${seq}`)
    rows.push({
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
      alarm_count: alarmStats[key]?.count || 0,
      last_alarm: alarmStats[key]?.last_time || null,
    })
  }

  const meta = {
    updated_at: new Date().toISOString().slice(0, 19).replace('T', ' '),
    build_ms: Date.now() - t0,
    scope: PATH_KW.join('/'),
    roll_total: rows.length,
    roll_raw: rollsRaw.length,
    roll_dup: rollDup,
    motor_total: Object.keys(motors).length,
    motor_raw: motorsRaw.length,
    motor_dup: motorDup,
    roll_cycle: rollCycle,
    roll_cycle_src: rollCycleSrc,
    motor_cycle: MOTOR_CYCLE,
    mileage_params: { diameter_mm: ROLL_DIAMETER_M * 1000, effective_rpm: EFFECTIVE_RPM, km_per_day: Math.round(KM_PER_DAY * 100) / 100 },
    warn_ratio: WARN_RATIO,
    over_ratio: OVER_RATIO,
    no_motor: noMotor,
  }
  console.log(`[EHM] ${meta.roll_total} rollers, ${meta.motor_total} motors in ${meta.build_ms}ms`)
  return { rows, meta, histIndex, byEntity }
}

function sortRows(rows, sort = 'seq', order = 'asc') {
  const STATUS_ORD = { '超期': 3, '预警': 2, '正常': 1 }
  const dir = order === 'desc' ? -1 : 1
  return [...rows].sort((a, b) => {
    let x, y
    if (sort === 'seq') { x = [a.grp, a.seq]; y = [b.grp, b.seq] }
    else { x = a[sort]; y = b[sort] }
    if (sort === 'seq') {
      const c = x[0].localeCompare(y[0])
      return c !== 0 ? c * dir : (x[1] - y[1]) * dir
    }
    if (sort?.endsWith('_status')) { x = STATUS_ORD[x] || 0; y = STATUS_ORD[y] || 0 }
    if (x == null && y == null) return 0
    if (x == null) return 1
    if (y == null) return -1
    if (typeof x === 'number' && typeof y === 'number') return (x - y) * dir
    return String(x).localeCompare(String(y)) * dir
  })
}

function filterRows(rows, group = 'all', statusFilter = 'all', kw = null) {
  let out = rows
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
  ['grp', '组'], ['seq', '辊道'],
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
        return { rows: d, meta: { updated_at: 'cached', roll_cycle: ROLL_CYCLE_FALLBACK, motor_cycle: MOTOR_CYCLE }, histIndex: {}, byEntity: {} }
      }
      if (d.rows) return { ...d, byEntity: d.byEntity || {} }
    }
  } catch (e) { console.log('[EHM] cache load err:', e.message) }
  return null
}

async function getEhmData(force = false) {
  const now = Date.now()
  if (!force && _ehm.rows.length && (now - _ehm.ts) < EHM_CACHE_TTL) return _ehm
  try {
    console.log('[EHM] Fetching rollers (matNameSpec=层冷辊道)...')
    const rollsRaw = await ehmFetchAll({ matNameSpec: '层冷辊道' })
    console.log('[EHM] Fetching motors (matCode=29106040030014)...')
    const motorsRaw = await ehmFetchAll({ matCode: '29106040030014' })
    console.log('[EHM] Querying alarm stats...')
    const alarmStats = await getAlarmStatsByRoller()
    const result = processEhm(rollsRaw, motorsRaw, alarmStats)
    _ehm = { ts: Date.now(), ...result, error: null }
    try {
      const p = path.join(__dirname, 'roller_status_cache.json')
      fs.writeFileSync(p, JSON.stringify({ rows: _ehm.rows, meta: _ehm.meta, histIndex: _ehm.histIndex, byEntity: _ehm.byEntity }), 'utf-8')
    } catch (e) { console.log('[EHM] cache save err:', e.message) }
  } catch (e) {
    console.log('[EHM] build err:', e.message)
    _ehm.error = e.message
    if (!_ehm.rows.length) {
      const cached = loadEhmLocalCache()
      if (cached) { _ehm = { ts: Date.now(), ...cached, error: `API失败,使用缓存` }; return _ehm }
      throw e
    }
  }
  return _ehm
}

function buildOverview(data, group, statusF, kw, sort, order) {
  const { rows, meta, histIndex } = data
  const groups = [...new Set(rows.map(r => r.grp))].sort()
  const filtered = filterRows(rows, group, statusF, kw)
  const sorted = sortRows(filtered, sort, order)
  return {
    meta,
    cache: { cached: !!data.rows.length, age_seconds: Math.floor((Date.now() - data.ts) / 1000), ttl: EHM_CACHE_TTL / 1000, last_error: data.error },
    groups: { list: groups, count: Object.fromEntries(groups.map(g => [g, rows.filter(r => r.grp === g).length])) },
    stats_all: calcStats(rows),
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

// GET /api/roller-status → overview
app.get('/api/roller-status', async (req, res) => {
  try {
    const data = await getEhmData()
    const { group, status: sf, kw, sort, order } = req.query
    const ov = buildOverview(data, group || 'all', sf || 'all', kw || null, sort || 'seq', order || 'asc')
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
    const { group, status: sf, sort, order } = req.query
    const filtered = filterRows(data.rows, group || 'all', sf || 'all')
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

const PORT = 8080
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
