import { describe, it, expect, beforeEach, vi } from 'vitest'

function _mockStorage() {
  const map = new Map()
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
    clear: () => map.clear(),
  }
}

beforeEach(() => {
  vi.resetModules()
  const ls = _mockStorage()
  const ss = _mockStorage()
  const reload = vi.fn()
  vi.stubGlobal('window', { crypto: globalThis.crypto })
  vi.stubGlobal('localStorage', ls)
  vi.stubGlobal('sessionStorage', ss)
  vi.stubGlobal('location', { origin: 'https://example.test', reload })
})

describe('client.js', () => {
  it('filters unsafe URL schemes in _safeUrl', async () => {
    const { _safeUrl } = await import('../client')
    expect(_safeUrl('https://yz.chsi.com.cn/a')).toBe('https://yz.chsi.com.cn/a')
    expect(_safeUrl('http://localhost:8000/x')).toBe('http://localhost:8000/x')
    expect(_safeUrl('javascript:alert(1)')).toBeUndefined()
    expect(_safeUrl('data:text/html,hi')).toBeUndefined()
  })

  it('throttles concurrent 401 token reloads within 2s window', async () => {
    localStorage.setItem('ky_token', 't:stale-token')
    vi.stubGlobal('fetch', vi.fn(async () => ({ status: 401, ok: false })))
    const { ky } = await import('../client')
    await Promise.all([ky('/api/threads'), ky('/api/limits/me')])
    expect(location.reload).toHaveBeenCalledTimes(1)
    expect(localStorage.getItem('ky_token')).toBeNull()
  })
})
