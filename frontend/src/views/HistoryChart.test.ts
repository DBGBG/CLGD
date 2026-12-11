import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

// echarts 在 jsdom 下无法绘制 canvas，这里只校验 setOption 入参
const setOption = vi.fn()
const dispose = vi.fn()

vi.mock('echarts', () => {
  class LinearGradient {
    constructor(...args: unknown[]) { void args }
  }
  return {
    init: vi.fn(() => ({ setOption, dispose, resize: vi.fn() })),
    graphic: { LinearGradient },
  }
})

vi.mock('element-plus', () => ({ ElMessage: { error: vi.fn() } }))

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn() }),
  useRoute: () => ({ query: { rollerIds: '301' } }),
}))

const getCurrentData = vi.fn()
const getRollerHistoryBatch = vi.fn()

vi.mock('@/api/dashboard', () => ({
  getCurrentData: (...args: unknown[]) => getCurrentData(...args),
  getRollerHistoryBatch: (...args: unknown[]) => getRollerHistoryBatch(...args),
}))

import HistoryChart from './HistoryChart.vue'

const ATTR_ID = 1001
// 两天查询的真实量级（约 172,675 点），此前 Math.max(...vals) 在此规模下栈溢出
const POINT_COUNT = 172675

function buildPoints(n: number) {
  const start = Date.parse('2026-11-26T00:00:00+08:00')
  const step = Math.floor((48 * 3600 * 1000) / n)
  const pts = new Array(n)
  for (let i = 0; i < n; i++) {
    pts[i] = {
      attrId: ATTR_ID,
      currentValue: 50 + (i % 100) / 100,
      recordTime: new Date(start + i * step).toISOString(),
    }
  }
  return pts
}

describe('HistoryChart 大数据量查询', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    getCurrentData.mockResolvedValue({
      data: {
        1001: { id: 301, seq: 1, desc: '测试辊道', attr_id: ATTR_ID, instance_name: 'R1', current: 50, group: 'G1' },
      },
    })
    getRollerHistoryBatch.mockResolvedValue({ data: { [String(ATTR_ID)]: buildPoints(POINT_COUNT) } })
  })

  it('两天 17 万点可完成统计与渲染，不触发堆栈溢出', async () => {
    const wrapper = mount(HistoryChart, {
      global: {
        stubs: {
          ElButton: true,
          ElSelect: true,
          ElOption: true,
          ElOptionGroup: true,
          ElDatePicker: true,
          ElTag: true,
          ElEmpty: true,
        },
        directives: { loading: {} },
      },
    })

    await flushPromises()
    await nextTick()

    const text = wrapper.text()
    // 全量点数与统计摘要正常输出
    expect(text).toMatch(/172,?675/)
    expect(text).toMatch(/48小时/)
    expect(text).not.toMatch(/NaN|Infinity/)

    // 图表只接收降采样后的数据
    expect(setOption).toHaveBeenCalledTimes(1)
    const option = setOption.mock.calls[0][0]
    const dataSeries = option.series.filter((s: any) => s.type === 'line' && Array.isArray(s.data) && s.data.length > 0)
    expect(dataSeries).toHaveLength(1)
    expect(dataSeries[0].data.length).toBeGreaterThan(0)
    expect(dataSeries[0].data.length).toBeLessThanOrEqual(10000)

    wrapper.unmount()
  })
})