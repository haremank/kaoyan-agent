// R50 + REQ-2: SSE 事件消费（提问流 + 主动取消 + 断点续写）。
import { ky } from './client'
import { getThreadId } from './session'

function _newIdemKey() {
  return (globalThis.crypto?.randomUUID?.()
    || `k-${Date.now()}-${Math.random().toString(16).slice(2)}`)
}

function _emitEvent(h, eventType, p) {
  if (eventType === 'meta') h.onMeta?.(p)
  else if (eventType === 'step') h.onStep?.(p)
  else if (eventType === 'thinking') h.onThinking?.(p)
  else if (eventType === 'token') h.onToken?.(p)
  else if (eventType === 'notice') h.onNotice?.(p)
  else if (eventType === 'chart') h.onChart?.(p)
  else if (eventType === 'webimg') h.onWebImg?.(p)
  else if (eventType === 'citations') h.onCitations?.(p)
  else if (eventType === 'queue') h.onQueue?.(p)
  else if (eventType === 'done') h.onDone?.(p)
}

function _createSseParser(h, onLastId) {
  return (block) => {
    let eventType = ''
    const dataLines = []
    const norm = String(block || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n')
    for (const line of norm.split('\n')) {
      if (line.startsWith('id:')) onLastId?.(line.slice(3).trim())
      else if (line.startsWith('event:')) eventType = line.slice(6).trim()
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim())
    }
    if (!dataLines.length) return
    const raw = dataLines.join('\n')
    if (!raw) return
    try {
      const p = JSON.parse(raw)
      _emitEvent(h, eventType, p)
    } catch { /* 非 JSON 块忽略 */ }
  }
}

async function _consumeSse(resp, dispatch, idleTimeoutMs = 45000) {
  const reader = resp.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  while (true) {
    let timer = null
    const readRes = await Promise.race([
      reader.read(),
      new Promise((_, reject) => {
        timer = setTimeout(() => {
          reader.cancel().catch(() => {})
          reject(new TypeError('SSE 读取超时，正在尝试重连'))
        }, idleTimeoutMs)
      }),
    ]).finally(() => { if (timer) clearTimeout(timer) })
    const { done, value } = readRes
    if (done) break
    // 统一 CRLF/CR 换行，但保留缓冲末尾孤立 `\r` 待下一 chunk 合并，防跨 chunk 误切成 `\n\n`
    buf = (buf + decoder.decode(value, { stream: true }))
      .replace(/\r\n/g, '\n')
      .replace(/\r(?!$)/g, '\n')
    const blocks = buf.split('\n\n')
    buf = blocks.pop()
    for (const block of blocks) dispatch(block)
  }
  const tail = buf.replace(/\r/g, '\n').trim()
  if (tail) dispatch(tail)
}

async function _readErr(resp, fallbackMsg) {
  let detail = `${fallbackMsg}（${resp.status}）`
  let code = ''
  try {
    const j = await resp.json()
    if (j?.detail) detail = j.detail
    code = j?.code || ''
  } catch { /* 忽略 */ }
  const err = new Error(detail)
  err.code = code
  // Keep rate-limit metadata on the error so the UI can offer a real upgrade
  // path instead of rendering a bare 429 string.
  err.status = resp.status
  err.scope = resp.headers.get('X-RateLimit-Scope') || ''
  err.retryAfter = resp.headers.get('Retry-After') || ''
  err.upgradeRequired = resp.headers.get('X-Upgrade-Required') === '1'
  err.reverifyRequired = resp.headers.get('X-Reverify-Required') === '1'
  return err
}

// S3：网络抖动时的指数退避重试。仅重试纯网络错误（fetch TypeError / WebKit NetworkError）
// 及可选的网关瞬态 502/503/504；4xx（含 429 限流）、AbortError 及前端解析/回调异常绝不重试。
const _RETRYABLE_HTTP_STATUS = new Set([502, 503, 504])
function _isRetryableNetworkError(err) {
  if (!err || err.name === 'AbortError') return false
  if (err instanceof TypeError) return true
  if (err.name === 'NetworkError') return true
  if (err.status != null && _RETRYABLE_HTTP_STATUS.has(Number(err.status))) return true
  return false
}

function _sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      const e = new Error('Aborted')
      e.name = 'AbortError'
      reject(e)
      return
    }
    const t = setTimeout(() => { signal?.removeEventListener?.('abort', onAbort); resolve() }, ms)
    const onAbort = () => {
      clearTimeout(t)
      const e = new Error('Aborted')
      e.name = 'AbortError'
      reject(e)
    }
    signal?.addEventListener?.('abort', onAbort, { once: true })
  })
}

/**
 * withBackoff(fn, { tries, base, signal })：fn 抛可重试错误时按 base·2^(n-1)·jitter 退避后重试，
 * jitter ∈ [0.5, 1.5) 避免断网恢复瞬间的惊群。tries 次仍失败则抛最后一次的错误。
 */
async function withBackoff(fn, { tries = 3, base = 500, signal } = {}) {
  let lastErr
  for (let attempt = 1; attempt <= tries; attempt++) {
    try {
      return await fn(attempt)
    } catch (err) {
      lastErr = err
      if (attempt === tries || !_isRetryableNetworkError(err)) throw err
      const jitter = 0.5 + Math.random()
      await _sleep(Math.round(base * (2 ** (attempt - 1)) * jitter), signal)
    }
  }
  throw lastErr
}

// ---------- SSE 消费（R11 事件协议） ----------
async function askStream(question, h, opts = {}) {
  let body, headers
  if (opts.image && opts.image.blob) {
    const fd = new FormData()
    fd.append('q', question || '')
    if (getThreadId()) fd.append('thread_id', getThreadId())
    if (opts.effort) fd.append('effort', opts.effort)
    if (opts.web) fd.append('web', opts.web)
    if (opts.lane) fd.append('lane', opts.lane)
    fd.append('image', opts.image.blob, 'upload.jpg')
    body = fd
    headers = {}
  } else {
    const form = { q: question }
    if (getThreadId()) form.thread_id = getThreadId()
    if (opts.effort) form.effort = opts.effort
    if (opts.web) form.web = opts.web
    if (opts.lane) form.lane = opts.lane
    body = new URLSearchParams(form).toString()
    headers = { 'Content-Type': 'application/x-www-form-urlencoded' }
  }
  headers = { ...headers, 'Idempotency-Key': opts.idempotencyKey || _newIdemKey() }

  let lastId = ''
  const dispatch = _createSseParser(h, (id) => { lastId = id })
  const post = (extra = {}) => ky('/api/ask', {
    method: 'POST', headers: { ...headers, ...extra }, body,
    signal: opts.signal,
  })

  let httpError = false
  let retryableHttp = false
  try {
    const resp = await post()
    if (!resp.ok) {
      httpError = true
      retryableHttp = [502, 503, 504].includes(resp.status)
      throw await _readErr(resp, '请求失败')
    }
    await _consumeSse(resp, dispatch)
  } catch (err) {
    if (err?.name === 'AbortError') throw err
    if (httpError && !retryableHttp) throw err
    if (!retryableHttp && !_isRetryableNetworkError(err)) throw err
    if (!lastId) {
      if (!retryableHttp) throw err
      await withBackoff(async () => {
        const r = await post()
        if (!r.ok) {
          if (![502, 503, 504].includes(r.status)) throw Object.assign(await _readErr(r, '请求失败'), { __fatal: true })
          throw await _readErr(r, '请求失败')
        }
        await _consumeSse(r, dispatch)
      }, { signal: opts.signal, retries: 2, baseMs: 500, shouldRetry: (e) => !e?.__fatal && e?.name !== 'AbortError' })
      return
    }
    // S3：断点续传带指数退避（500ms→1s→… ，共 3 次）。lastId 由 dispatch 回调持续更新，
    // 每次重试都携带最新游标，续传中途再断线也能接着续。
    await withBackoff(async () => {
      const resp = await post({ 'Last-Event-ID': lastId })
      if (!resp.ok) throw await _readErr(resp, '续传失败')
      await _consumeSse(resp, dispatch)
    }, { tries: 3, base: 500, signal: opts.signal })
  }
}

async function cancelAsk(requestId, opts = {}) {
  if (!requestId) return null
  try {
    const resp = await ky(`/api/ask/${encodeURIComponent(requestId)}/cancel`, {
      method: 'POST',
      ...(opts.keepalive ? { keepalive: true } : {}),
    })
    if (!resp.ok) return null
    return await resp.json().catch(() => ({}))
  } catch { return null }
}

async function detachAsk(requestId) {
  if (!requestId) return null
  try {
    const resp = await ky(`/api/ask/${encodeURIComponent(requestId)}/detach`, {
      method: 'POST',
      keepalive: true,
    })
    if (!resp.ok) return null
    return await resp.json().catch(() => ({}))
  } catch { return null }
}

async function attachStream(requestId, h, opts = {}) {
  if (!requestId) return
  const after = Math.max(0, Number(opts.after || 0))
  const resp = await ky(`/api/ask/${encodeURIComponent(requestId)}/events?after=${after}`, {
    method: 'GET',
    signal: opts.signal,
  })
  if (!resp.ok) throw await _readErr(resp, '续流失败')
  const dispatch = _createSseParser(h, (id) => { h.onLastId?.(id) })
  await _consumeSse(resp, dispatch)
}

async function continueStream({ requestId = '', threadId = '', partialText = '', q = '' }, h, opts = {}) {
  const form = {
    request_id: requestId || '',
    partial_text: partialText || '',
    q: q || '',
  }
  if (threadId || getThreadId()) form.thread_id = threadId || getThreadId()
  const resp = await ky('/api/ask/continue', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded',
      'Idempotency-Key': opts.idempotencyKey || _newIdemKey(),
    },
    body: new URLSearchParams(form).toString(),
    signal: opts.signal,
  })
  if (!resp.ok) throw await _readErr(resp, '续写失败')
  const dispatch = _createSseParser(h, (id) => { h.onLastId?.(id) })
  await _consumeSse(resp, dispatch)
}

export { askStream, cancelAsk, detachAsk, attachStream, continueStream, _createSseParser, _consumeSse, withBackoff }
