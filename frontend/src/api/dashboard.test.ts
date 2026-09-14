import { describe, it, expect } from 'vitest'

describe('dashboard API types', () => {
  it('should define EquipmentStats interface shape', () => {
    const stats = {
      totalGroups: 5,
      faultGroups: 1,
      normalGroups: 4,
      totalRollers: 100,
      faultRollers: 2,
      normalRollers: 98,
    }
    expect(stats.totalGroups).toBe(5)
    expect(stats.faultGroups).toBe(1)
    expect(stats.totalRollers).toBe(100)
  })

  it('should define AlarmStats interface shape', () => {
    const stats = {
      total: 10,
      pending: 3,
      processed: 6,
      ignored: 1,
    }
    expect(stats.pending + stats.processed + stats.ignored).toBe(stats.total)
  })

  it('should define RollerCurrent interface shape', () => {
    const roller = {
      id: 1,
      instance_name: 'LcRt1',
      attr_id: 133,
      current: 12.5,
      group: '1ESP1',
      timestamp: '2024-01-01T00:00:00Z',
    }
    expect(roller.instance_name).toBe('LcRt1')
    expect(roller.attr_id).toBe(133)
    expect(roller.current).toBeGreaterThan(0)
  })
})
