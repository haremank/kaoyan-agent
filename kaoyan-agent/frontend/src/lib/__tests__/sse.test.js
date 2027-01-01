import { describe, it, expect, beforeEach, vi } from 'vitest'

function _streamFromChunks(chunks) {
  const enc = new TextEncoder()
  let idx = 0
  return {
    body: {
      getReader: () => ({
        read: async () => {
          if (idx >= chunks.length) return { done: true, value: undefined }
          return { done: false, value: enc.encode(chunks[idx++]) }
        },
      }),
    },
  }
}

beforeEach(() => {
  vi.resetModules()
  const store = new Map()
  vi.stubGlobal('window', { crypto: globalThis.crypto })
  vi.stubGlobal('localStorage', {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  })
  vi.stubGlobal('sessionStorage', {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
  })
  vi.stubGlobal('location', { origin: 'https://example.test', reload: vi.fn() })
})

describe('sse.js', () => {
  it('handles CRLF frames even when \\r and \\n split across chunk boundaries', async () => {
    const { _createSseParser, _consumeSse } = await import('../sse')
    const events = []
    const lastIds = []
    const dispatch = _createSseParser({
      onToken: (p) => events.push(['token', p.text]),
      onDone: (p) => events.push(['done', p.verify]),
    }, (id) => lastIds.push(id))

    const resp = _streamFromChunks([
      'id: 1\r',
      '\nevent: token\r\ndata: {"text":"你好"}\r\n\r\n',
      'id: 2\r\nevent: done\r\ndata: {"verify":"pass"}\r\n\r\n',
    ])
    await _consumeSse(resp, dispatch)
    expect(lastIds).toEqual(['1', '2'])
    expect(events).toEqual([['token', '你好'], ['done', 'pass']])
  })

  it('continueStream attaches Idempotency-Key header and emits done event', async () => {
    let seenHeaders = null
    vi.stubGlobal('fetch', vi.fn(async (_url, init) => {
      seenHeaders = init.headers
      return {
        ok: true,
        status: 200,
        ..._streamFromChunks(['event: done\ndata: {"verify":"pass","final_text":"ok"}\n\n']),
      }
    }))
    const { continueStream } = await import('../sse')
    const done = []
    await continueStream({ requestId: 'r1', partialText: 'p' }, { onDone: (d) => done.push(d) })
    expect(seenHeaders['Idempotency-Key']).toBeTruthy()
    expect(done).toEqual([{ verify: 'pass', final_text: 'ok' }])
  })

  describe('askStream 断点续传退避（S3 withBackoff）', () => {
    // 首连先吐一个带 id 的 token 事件再断流；之后每次续传按 resumeSteps 决定行为：
    // 元素为 Error → throw（网络错误）；为函数 → 返回其结果（如自定义非 ok Response）；
    // 无对应元素 → 成功续传。这样续传分支的 mock 顺序天然正确，无需二次覆盖。
    function _mockAskSequence({ resumeSteps = [] } = {}) {
      let calls = 0
      const seenLastEventId = []
      const fetchMock = vi.fn(async (_url, init) => {
        calls++
        if (calls === 1) {
          return {
            ok: true, status: 200,
            body: {
              getReader: () => {
                let n = 0
                return {
                  read: async () => {
                    n++
                    if (n === 1) return { done: false, value: new TextEncoder().encode('id: 7\nevent: token\ndata: {"text":"前半"}\n\n') }
                    throw new TypeError('network: stream cut')
                  },
                }
              },
            },
          }
        }
        seenLastEventId.push(init.headers['Last-Event-ID'])
        const step = resumeSteps[calls - 2]
        if (step instanceof Error) throw step
        if (typeof step === 'function') return step()
        return {
          ok: true, status: 200,
          ..._streamFromChunks(['event: token\ndata: {"text":"后半"}\n\n', 'event: done\ndata: {"verify":"pass"}\n\n']),
        }
      })
      vi.stubGlobal('fetch', fetchMock)
      return { fetchMock, seenLastEventId }
    }

    it('retries resume with exponential backoff and resumes from the latest Last-Event-ID', async () => {
      vi.useFakeTimers()
      try {
        const { fetchMock, seenLastEventId } = _mockAskSequence({
          resumeSteps: [new TypeError('network'), new TypeError('network')],
        })
        const { askStream } = await import('../sse')
        const tokens = []
        const p = askStream('q', { onToken: (e) => tokens.push(e.text) })
        // 每次失败后进入退避（≤1.5s）；逐段推进时间让其完成 3 次续传
        for (let i = 0; i < 12; i++) {
          await vi.advanceTimersByTimeAsync(2000)
          await Promise.resolve()
        }
        await p
        expect(fetchMock).toHaveBeenCalledTimes(4)         // 1 首连 + 3 续传
        expect(seenLastEventId).toEqual(['7', '7', '7'])   // 每次都带最新游标
        expect(tokens).toEqual(['前半', '后半'])
      } finally {
        vi.useRealTimers()
      }
    })

    it('gives up after tries and surfaces the network error', async () => {
      vi.useFakeTimers()
      try {
        const { fetchMock } = _mockAskSequence({
          resumeSteps: [new TypeError('network'), new TypeError('network'), new TypeError('network')],
        })
        const { askStream } = await import('../sse')
        const p = askStream('q', {})
        p.catch(() => {})
        for (let i = 0; i < 12; i++) {
          await vi.advanceTimersByTimeAsync(2000)
          await Promise.resolve()
        }
        await expect(p).rejects.toThrow('network')
        expect(fetchMock).toHaveBeenCalledTimes(4)         // 不超过 tries=3 次续传
      } finally {
        vi.useRealTimers()
      }
    })

    it('does not retry an HTTP error on resume (only network TypeError is retryable)', async () => {
      // 续传返回 429：带 status 的错误不重试。_readErr 会读 headers，mock 需给完整 Response 形状。
      const { fetchMock } = _mockAskSequence({
        resumeSteps: [() => ({ ok: false, status: 429, headers: new Headers(), json: async () => ({ detail: '限流' }) })],
      })
      const { askStream } = await import('../sse')
      await expect(askStream('q', {})).rejects.toThrow('限流')
      expect(fetchMock).toHaveBeenCalledTimes(2)            // 首连 + 1 次续传，不再重试
    })

    it('does not retry when the user aborts during resume', async () => {
      const ac = new AbortController()
      const abortErr = Object.assign(new Error('aborted'), { name: 'AbortError' })
      const { fetchMock } = _mockAskSequence({ resumeSteps: [() => { ac.abort(); throw abortErr }] })
      const { askStream } = await import('../sse')
      const p = askStream('q', {}, { signal: ac.signal })
      await expect(p).rejects.toMatchObject({ name: 'AbortError' })
      expect(fetchMock).toHaveBeenCalledTimes(2)            // 首连 + 1 次续传，中止后不再重试
    })

    it('does not resume at all when the first request fails before any event id', async () => {
      vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline') }))
      const { askStream } = await import('../sse')
      await expect(askStream('q', {})).rejects.toThrow('offline')
      expect(fetch).toHaveBeenCalledTimes(1)
    })
  })
})
