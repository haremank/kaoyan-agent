import { describe, it, expect, beforeEach, vi } from 'vitest'

function _mockStorage() {
  const map = new Map()
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
  }
}

beforeEach(() => {
  vi.resetModules()
  vi.stubGlobal('sessionStorage', _mockStorage())
})

describe('adminUtil safeHttpUrl & 401 event', () => {
  it('allows only http(s) URLs', async () => {
    const { safeHttpUrl } = await import('../../adminUtil')
    expect(safeHttpUrl('https://example.com/x')).toBe('https://example.com/x')
    expect(safeHttpUrl('http://example.com')).toBe('http://example.com')
    expect(safeHttpUrl('javascript:alert(1)')).toBe('')
    expect(safeHttpUrl('data:text/html,x')).toBe('')
    expect(safeHttpUrl('')).toBe('')
  })

  it('dispatches UNAUTH_EVENT and clears token on 401', async () => {
    const events = []
    vi.stubGlobal('window', { dispatchEvent: (e) => events.push(e.type) })
    vi.stubGlobal('fetch', vi.fn(async () => ({ status: 401, ok: false })))
    const mod = await import('../../adminUtil')
    sessionStorage.setItem(mod.TOKEN_KEY, 'stale')
    await expect(mod.api('/api/admin/whoami')).rejects.toThrow('401')
    expect(sessionStorage.getItem(mod.TOKEN_KEY)).toBeNull()
    expect(events).toContain(mod.UNAUTH_EVENT)
  })
})
