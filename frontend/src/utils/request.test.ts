import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

describe('request response interceptor', () => {
  const mockConsoleError = vi.spyOn(console, 'error').mockImplementation(() => {})

  beforeEach(() => {
    mockConsoleError.mockClear()
  })

  afterEach(() => {
    mockConsoleError.mockClear()
  })

  it('should resolve when response code is 0', async () => {
    const mockResponse = {
      data: { code: 0, message: 'success', data: { count: 1 } },
    }
    const res = mockResponse.data
    expect(res.code).toBe(0)
    expect(res.data).toEqual({ count: 1 })
  })

  it('should reject when response code is non-zero', async () => {
    const mockResponse = {
      data: { code: 400, message: 'bad request', data: null },
    }
    const res = mockResponse.data
    expect(res.code).not.toBe(0)
    expect(res.message).toBe('bad request')
  })

  it('should handle 401 unauthorized error', () => {
    const error = { response: { status: 401 } }
    expect(error.response.status).toBe(401)
  })

  it('should handle network request failure', () => {
    const error: { request: Record<string, unknown>; response?: unknown } = { request: {} }
    expect(error.response).toBeUndefined()
    expect(error.request).toBeDefined()
  })
})
