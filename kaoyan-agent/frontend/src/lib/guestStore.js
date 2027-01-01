// Phase 1: 游客会话本地热缓存（IndexedDB 为主，降级 localStorage）+ 云端权威合并 + 公用设备彻底清理。
const DB_NAME = 'kaoyan-guest-store-v1'
const STORE_NAME = 'threads'
const LS_FALLBACK_PREFIX = 'ky_guest_threads_fb_'
const MAX_CACHED_THREADS = 30
const MAX_CACHED_MESSAGES = 80

let _dbPromise = null

function _hasIndexedDb() {
  return typeof window !== 'undefined' && typeof window.indexedDB !== 'undefined'
}

function _openDb() {
  if (!_hasIndexedDb()) return Promise.resolve(null)
  if (_dbPromise) return _dbPromise
  _dbPromise = new Promise((resolve) => {
    try {
      const req = window.indexedDB.open(DB_NAME, 1)
      req.onupgradeneeded = () => {
        const db = req.result
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          const st = db.createObjectStore(STORE_NAME, { keyPath: 'key' })
          st.createIndex('by_device', 'deviceId', { unique: false })
        }
      }
      req.onsuccess = () => resolve(req.result)
      req.onerror = () => resolve(null)
    } catch {
      resolve(null)
    }
  })
  return _dbPromise
}

function _threadKey(deviceId, threadId) {
  return `${deviceId}::${threadId}`
}

export function getGuestDeviceId() {
  try {
    const raw = localStorage.getItem('ky_owner') || ''
    return raw.startsWith('d:') ? raw.slice(2) : ''
  } catch {
    return ''
  }
}

export function rotateGuestDeviceId() {
  try {
    const b = new Uint8Array(16)
    if (globalThis.crypto?.getRandomValues) globalThis.crypto.getRandomValues(b)
    else for (let i = 0; i < b.length; i++) b[i] = Math.floor(Math.random() * 256)
    const next = 'd:' + Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('')
    localStorage.setItem('ky_owner', next)
    return next.slice(2)
  } catch {
    return ''
  }
}

function _trimMessages(msgs) {
  if (!Array.isArray(msgs)) return []
  return msgs.slice(-MAX_CACHED_MESSAGES).map((m) => ({
    role: m.role,
    text: typeof m.text === 'string' ? m.text : String(m.content || ''),
    _id: m._id || m.id || undefined,
    charts: Array.isArray(m.charts) ? m.charts : [],
    citations: Array.isArray(m.citations) ? m.citations.slice(0, 20) : [],
    webimgs: Array.isArray(m.webimgs) ? m.webimgs : (Array.isArray(m.web_images) ? m.web_images : []),
    imageIds: Array.isArray(m.imageIds) ? m.imageIds : (Array.isArray(m.image_ids) ? m.image_ids : []),
    stopped: !!m.stopped,
    canContinue: !!(m.canContinue ?? m.can_continue),
    requestId: m.requestId || m.request_id || '',
  }))
}

function _readFb(deviceId) {
  if (!deviceId) return []
  try {
    const raw = localStorage.getItem(LS_FALLBACK_PREFIX + deviceId)
    const arr = raw ? JSON.parse(raw) : []
    return Array.isArray(arr) ? arr : []
  } catch {
    return []
  }
}

function _writeFb(deviceId, rows) {
  if (!deviceId) return
  try {
    const sorted = [...rows]
      .sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')))
      .slice(0, MAX_CACHED_THREADS)
    // localStorage 兜底只留最近摘要与消息体（超 512KB 则裁剪最旧消息内容）
    let serialized = JSON.stringify(sorted)
    while (serialized.length > 512000 && sorted.length > 1) {
      sorted.pop()
      serialized = JSON.stringify(sorted)
    }
    localStorage.setItem(LS_FALLBACK_PREFIX + deviceId, serialized)
  } catch { /* 存储配额满时静默降级 */ }
}

async function _readAllIdb(deviceId) {
  const db = await _openDb()
  if (!db) return null
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, 'readonly')
      const idx = tx.objectStore(STORE_NAME).index('by_device')
      const req = idx.getAll(deviceId)
      req.onsuccess = () => resolve(Array.isArray(req.result) ? req.result : [])
      req.onerror = () => resolve([])
    } catch {
      resolve(null)
    }
  })
}

async function _putIdb(entry) {
  const db = await _openDb()
  if (!db) return false
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, 'readwrite')
      tx.objectStore(STORE_NAME).put(entry)
      tx.oncomplete = () => resolve(true)
      tx.onerror = () => resolve(false)
    } catch {
      resolve(false)
    }
  })
}

async function _delIdbKeys(keys) {
  if (!keys.length) return
  const db = await _openDb()
  if (!db) return
  await new Promise((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, 'readwrite')
      const st = tx.objectStore(STORE_NAME)
      for (const k of keys) st.delete(k)
      tx.oncomplete = () => resolve()
      tx.onerror = () => resolve()
    } catch {
      resolve()
    }
  })
}

export async function listLocalThreads(deviceId) {
  if (!deviceId) return []
  const idbRows = await _readAllIdb(deviceId)
  const rows = idbRows !== null ? idbRows : _readFb(deviceId)
  return [...rows]
    .sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')))
    .slice(0, MAX_CACHED_THREADS)
}

export async function getLocalThread(deviceId, threadId) {
  if (!deviceId || !threadId) return null
  const rows = await listLocalThreads(deviceId)
  return rows.find((r) => r.thread_id === threadId) || null
}

export async function saveLocalThread(deviceId, thread) {
  if (!deviceId || !thread?.thread_id) return
  const prev = await getLocalThread(deviceId, thread.thread_id)
  const entry = {
    key: _threadKey(deviceId, thread.thread_id),
    deviceId,
    thread_id: thread.thread_id,
    title: thread.title || prev?.title || '新会话',
    school: thread.school ?? prev?.school ?? null,
    updated_at: thread.updated_at || new Date().toISOString(),
    synced: thread.synced !== undefined ? !!thread.synced : (prev?.synced ?? true),
    messages: thread.messages ? _trimMessages(thread.messages) : (prev?.messages || []),
  }
  const ok = await _putIdb(entry)
  if (ok) {
    const all = await _readAllIdb(deviceId)
    if (all && all.length > MAX_CACHED_THREADS) {
      const sorted = [...all].sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')))
      await _delIdbKeys(sorted.slice(MAX_CACHED_THREADS).map((x) => x.key))
    }
  } else {
    const fb = _readFb(deviceId).filter((x) => x.thread_id !== entry.thread_id)
    fb.unshift(entry)
    _writeFb(deviceId, fb)
  }
}

export async function deleteLocalThread(deviceId, threadId) {
  if (!deviceId || !threadId) return
  await _delIdbKeys([_threadKey(deviceId, threadId)])
  const fb = _readFb(deviceId).filter((x) => x.thread_id !== threadId)
  _writeFb(deviceId, fb)
}

export async function reconcileWithCloudThreads(deviceId, cloudThreads) {
  if (!deviceId || !Array.isArray(cloudThreads)) return cloudThreads || []
  const cloudMap = new Map(cloudThreads.map((t) => [t.thread_id, t]))
  const local = await listLocalThreads(deviceId)
  const toDeleteKeys = []

  // F-06：云端是权威来源——凡云端缺席的已同步条目一律裁剪，杜绝幽灵 404
  const keptUnsynced = []
  for (const row of local) {
    if (cloudMap.has(row.thread_id)) {
      const ct = cloudMap.get(row.thread_id)
      const cloudNewer = String(ct.updated_at || '') >= String(row.updated_at || '')
      if (cloudNewer || !row.synced) {
        await saveLocalThread(deviceId, {
          ...row,
          title: ct.title || row.title,
          school: ct.school ?? row.school,
          updated_at: ct.updated_at || row.updated_at,
          synced: true,
        })
      }
    } else if (row.synced === false) {
      keptUnsynced.push(row)
    } else {
      toDeleteKeys.push(_threadKey(deviceId, row.thread_id))
    }
  }
  if (toDeleteKeys.length) {
    await _delIdbKeys(toDeleteKeys)
    const fb = _readFb(deviceId).filter((r) => cloudMap.has(r.thread_id) || r.synced === false)
    _writeFb(deviceId, fb)
  }
  for (const ct of cloudThreads) {
    if (!local.some((l) => l.thread_id === ct.thread_id)) {
      await saveLocalThread(deviceId, { ...ct, synced: true })
    }
  }
  return [...cloudThreads, ...keptUnsynced]
    .sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')))
    .slice(0, MAX_CACHED_THREADS)
}

export async function hasGuestLocalData(deviceId) {
  if (!deviceId) return false
  const rows = await listLocalThreads(deviceId)
  return rows.length > 0
}

export async function clearGuestDeviceData(deviceId, { rotateDevice = false, clearCookie = false } = {}) {
  if (deviceId) {
    const idbRows = await _readAllIdb(deviceId)
    if (idbRows?.length) {
      await _delIdbKeys(idbRows.map((x) => x.key))
    }
    try {
      localStorage.removeItem(LS_FALLBACK_PREFIX + deviceId)
    } catch { /* ignore */ }
  }
  if (clearCookie && typeof fetch === 'function') {
    try {
      await fetch('/api/guest/session', { method: 'DELETE' })
    } catch { /* ignore */ }
  }
  if (rotateDevice) {
    return rotateGuestDeviceId()
  }
  return deviceId || ''
}
