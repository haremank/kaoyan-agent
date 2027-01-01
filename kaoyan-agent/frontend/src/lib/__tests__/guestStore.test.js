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
  vi.stubGlobal('window', { crypto: globalThis.crypto })
  vi.stubGlobal('localStorage', _mockStorage())
  vi.stubGlobal('sessionStorage', _mockStorage())
  vi.stubGlobal('location', { origin: 'https://example.test', reload: vi.fn() })
})

describe('guestStore & single-flight guest renewal', () => {
  it('reconciles with authoritative cloud threads and prunes stale synced entries', async () => {
    const store = await import('../guestStore')
    const did = 'dev0000111122223333'
    await store.saveLocalThread(did, {
      thread_id: 't-keep',
      title: '本地旧标题',
      updated_at: '2026-12-05T01:00:00Z',
      synced: true,
      messages: [{ role: 'user', text: 'hi' }],
    })
    await store.saveLocalThread(did, {
      thread_id: 't-evicted',
      title: '已被云端删除的会话',
      updated_at: '2026-12-05T00:00:00Z',
      synced: true,
      messages: [{ role: 'user', text: 'old' }],
    })
    await store.saveLocalThread(did, {
      thread_id: 't-draft',
      title: '本地未发送草稿',
      updated_at: '2026-12-05T02:00:00Z',
      synced: false,
      messages: [{ role: 'user', text: 'draft' }],
    })

    const merged = await store.reconcileWithCloudThreads(did, [
      { thread_id: 't-keep', title: '云端新标题', updated_at: '2026-12-05T03:00:00Z', school: '清华大学' },
    ])
    const ids = merged.map((x) => x.thread_id)
    expect(ids).toContain('t-keep')
    expect(ids).toContain('t-draft')
    expect(ids).not.toContain('t-evicted')
    expect(merged.find((x) => x.thread_id === 't-keep')?.title).toBe('云端新标题')

    const nextDid = await store.clearGuestDeviceData(did, { rotateDevice: true })
    expect(nextDid).not.toBe(did)
    expect(await store.listLocalThreads(did)).toHaveLength(0)
  })

  it('deduplicates concurrent 401 guest_session_required renewals and replays once', async () => {
    let renewed = false
    const renewFn = vi.fn(async () => {
      renewed = true
      return true
    })
    const fetchMock = vi.fn(async () => {
      if (!renewed) {
        const body = { detail: 'expired', code: 'guest_session_required' }
        return {
          status: 401,
          ok: false,
          clone: () => ({ json: async () => body }),
        }
      }
      return { status: 200, ok: true, json: async () => ({ ok: true }) }
    })
    vi.stubGlobal('fetch', fetchMock)

    const { ky, registerGuestRenewHandler } = await import('../client')
    registerGuestRenewHandler(renewFn)
    const [r1, r2] = await Promise.all([ky('/api/threads'), ky('/api/limits/me')])
    expect(r1.status).toBe(200)
    expect(r2.status).toBe(200)
    expect(renewFn).toHaveBeenCalledTimes(1)
  })
})
