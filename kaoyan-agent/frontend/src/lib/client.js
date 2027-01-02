// R50: 身份 / fetch / 图片压缩与附件缓存（原 App.jsx 工具块）。

// ---------- R20：身份（登录 u:<name> / 设备匿名 d:<rand>）与会话隔离 ----------
let _memOwner = ''
function _safeLsGet(k) { try { return localStorage.getItem(k) } catch { return null } }
function _safeLsSet(k, val) { try { localStorage.setItem(k, val) } catch { /* ignore */ } }
function _safeLsDel(k) { try { localStorage.removeItem(k) } catch { /* ignore */ } }

export function _cid() {
  const tok = _safeLsGet('ky_token')   // R22：登录签名凭证优先
  if (tok) return tok
  let v = _safeLsGet('ky_owner') || _memOwner
  if (!v || !v.startsWith('d:')) {
    // R27：匿名身份改用 128 位 CSPRNG（此前 Math.random ≈40bit 且可预测；身份
    // 是自报字符串，猜到别人 id 即读写其会话）
    const b = new Uint8Array(16)
    if (window.crypto?.getRandomValues) window.crypto.getRandomValues(b)
    else for (let i = 0; i < b.length; i++) b[i] = Math.floor(Math.random() * 256)
    v = 'd:' + Array.from(b, x => x.toString(16).padStart(2, '0')).join('')
    _memOwner = v
    _safeLsSet('ky_owner', v)
  }
  return v
}
// R22：URL 协议白名单（审核发现：分享页 href/src 直出可被 javascript: 注入 XSS）
// 同时剔除尾部可能误粘连的中文/全角标点与空白，避免链接 404
const _SAFE_URL_CUT_RX = /[\s\u2014-\u2026\u3000-\u303F\uFF00-\uFFEF\u4E00-\u9FFF].*$/
export function _safeUrl(u) {
  if (!u || typeof u !== 'string') return undefined
  const cleaned = u.trim().replace(_SAFE_URL_CUT_RX, '').replace(/[.,;:!?'"]+$/, '')
  if (!cleaned) return undefined
  try {
    const base = typeof location !== 'undefined' ? location.origin : 'http://localhost'
    const p = new URL(cleaned, base)
    return (p.protocol === 'http:' || p.protocol === 'https:') ? cleaned : undefined
  } catch { return undefined }
}

const _RELOAD_GUARD_KEY = 'ky_reload_ts'
let _reloadPending = false

function _isJavaJwt(val) {
  return Boolean(val && !val.startsWith('t:') && !val.startsWith('g1.') && !val.startsWith('d:') && val.split('.').length === 3 && val.length >= 40)
}

function _handle401Reload() {
  if (_reloadPending) return
  try {
    const now = Date.now()
    const prev = Number(sessionStorage.getItem(_RELOAD_GUARD_KEY) || '0')
    if (now - prev < 2000) return
    _reloadPending = true
    sessionStorage.setItem(_RELOAD_GUARD_KEY, String(now))
  } catch {
    _reloadPending = true
  }
  _safeLsDel('ky_token')
  _safeLsDel('ky_name')
  _safeLsDel('ky_tier')
  _safeLsDel('ky_platform_jwt')
  try {
    // Wave 6: 401 失效前尽量保留输入框草稿并标记提示，防止用户长问题无提示丢失
    const activeInput = document.querySelector('textarea[placeholder*="问"], textarea.ky-input, .ky-composer textarea')
    if (activeInput && activeInput.value && activeInput.value.trim()) {
      sessionStorage.setItem('ky_saved_draft', activeInput.value)
    }
    sessionStorage.setItem('ky_auth_expired_notice', '1')
    sessionStorage.removeItem('ky_gate')
  } catch { /* ignore */ }
  try { fetch('/api/v2/auth/logout', { method: 'POST', credentials: 'include', keepalive: true }).catch(() => {}) } catch { /* ignore */ }
  location.reload()
}

let _renewHandler = null
let _renewPromise = null

export function registerGuestRenewHandler(fn) {
  _renewHandler = typeof fn === 'function' ? fn : null
}

export async function renewGuestSessionOnce() {
  if (_renewPromise) return _renewPromise
  if (!_renewHandler) return false
  _renewPromise = Promise.resolve()
    .then(() => _renewHandler())
    .then((ok) => Boolean(ok))
    .catch(() => false)
    .finally(() => {
      _renewPromise = null
    })
  return _renewPromise
}

export async function ky(url, opt = {}) {
  const { _guestRetried, ...fetchOpt } = opt
  const r = await fetch(url, { ...fetchOpt, headers: { ...(fetchOpt.headers || {}), 'X-Client-Id': _cid() } })
  // R43 + Wave 4: Java RS256 Access JWT (15m TTL) silently refreshes via HttpOnly cookie before falling back to logout.
  const tokNow = _safeLsGet('ky_token') || ''
  if (r.status === 401 && tokNow) {
    if (_isJavaJwt(tokNow) && !opt._jwtRetried) {
      try {
        const { tryRefreshPlatformToken } = await import('./platformApi')
        const nextTok = await tryRefreshPlatformToken(tokNow)
        if (nextTok) {
          return fetch(url, { ...fetchOpt, headers: { ...(fetchOpt.headers || {}), 'X-Client-Id': nextTok } })
        }
      } catch { /* fall through to reload */ }
    }
    _handle401Reload()
    return r
  }
  // F-06：游客 12h 签名过期 → 单飞 ALTCHA 续签后原地重放一次，不清空草稿与状态
  if (r.status === 401 && !_safeLsGet('ky_token') && !_guestRetried && _renewHandler) {
    let body = null
    try {
      body = r.clone ? await r.clone().json() : null
    } catch { body = null }
    if (body?.code === 'guest_session_required') {
      const renewed = await renewGuestSessionOnce()
      if (renewed) {
        return fetch(url, { ...fetchOpt, headers: { ...(fetchOpt.headers || {}), 'X-Client-Id': _cid() } })
      }
    }
  }
  return r
}

export function kyPublic(url, opt = {}) {
  return fetch(url, opt)
}

let _authCfgPromise = null
const _AUTH_CFG_KEY = 'ky_auth_cfg_v1'
const _AUTH_CFG_TTL_MS = 5 * 60 * 1000
export function fetchAuthConfig({ force = false } = {}) {
  if (!force && !_authCfgPromise) {
    try {
      const raw = sessionStorage.getItem(_AUTH_CFG_KEY)
      if (raw) {
        const cached = JSON.parse(raw)
        if (cached && cached.ts && (Date.now() - cached.ts) < _AUTH_CFG_TTL_MS && cached.data) {
          _authCfgPromise = Promise.resolve(cached.data)
          return _authCfgPromise
        }
      }
    } catch { /* ignore storage errors */ }
  }
  if (!_authCfgPromise || force) {
    _authCfgPromise = kyJson('/api/auth/config', { public: true }).then((data) => {
      try { sessionStorage.setItem(_AUTH_CFG_KEY, JSON.stringify({ ts: Date.now(), data })) } catch { /* ignore */ }
      return data
    }).catch((err) => {
      _authCfgPromise = null
      throw err
    })
  }
  return _authCfgPromise
}

export async function kyJson(url, opt = {}) {
  const { public: isPublic = false, ...rest } = opt
  const r = await (isPublic ? kyPublic(url, rest) : ky(url, rest))
  const j = await r.json().catch(() => ({}))
  if (!r.ok) {
    const err = new Error(j.detail || `HTTP ${r.status}`)
    err.status = r.status
    err.data = j
    throw err
  }
  return j
}

export async function kyForm(path, body, { auth = false } = {}) {
  const headers = { 'Content-Type': 'application/x-www-form-urlencoded' }
  if (auth) headers['X-Client-Id'] = _safeLsGet('ky_token') || ''
  const r = await fetch(path, {
    method: 'POST',
    headers,
    body: new URLSearchParams(body).toString(),
  })
  if (auth && r.status === 401 && _safeLsGet('ky_token')) {
    _handle401Reload()
  }
  const j = await r.json().catch(() => ({}))
  if (!r.ok) {
    const err = new Error(j.detail || `HTTP ${r.status}`)
    err.status = r.status
    err.data = j
    throw err
  }
  return j
}

// ---------- R33：发图（前端先压缩，再随 multipart 与文字同发） ----------
export const IMG_MAX_EDGE = 1280      // 最长边上限（够看清表格文字，又不至于撑爆 5Mbps 出口）
export const IMG_QUALITY = 0.82
export function compressImage(file) {
  return new Promise((resolve, reject) => {
    const emit = (src, w0, h0) => {
      const scale = Math.min(1, IMG_MAX_EDGE / Math.max(w0, h0))
      const w = Math.max(1, Math.round(w0 * scale))
      const h = Math.max(1, Math.round(h0 * scale))
      const cv = document.createElement('canvas')
      cv.width = w; cv.height = h
      cv.getContext('2d').drawImage(src, 0, 0, w, h)
      cv.toBlob((b) => (b ? resolve({ blob: b, url: URL.createObjectURL(b), w, h })
                         : reject(new Error('图片处理后为空，换一张试试'))),
                'image/jpeg', IMG_QUALITY)
    }
    if (window.createImageBitmap) {
      createImageBitmap(file)
        .then((bmp) => {
          try {
            emit(bmp, bmp.width, bmp.height)
          } finally {
            if (typeof bmp.close === 'function') bmp.close()
          }
        })
        .catch(() => reject(new Error('这个图片格式读不了（试试 PNG / JPEG / WebP）')))
      return
    }
    const img = new Image()          // 兜底：老浏览器不走 createImageBitmap
    const u = URL.createObjectURL(file)
    img.onload = () => { emit(img, img.naturalWidth, img.naturalHeight); URL.revokeObjectURL(u) }
    img.onerror = () => { URL.revokeObjectURL(u); reject(new Error('这个图片格式读不了')) }
    img.src = u
  })
}

// 历史消息里的图片：`<img>` 发不出 X-Client-Id，匿名会话（d:…）会被自己的越权保护
// 挡成 404 → 统一走带凭证的 fetch 换 blob URL（匿名与登录都成立；服务端保持只认头，
// 不新增「用查询参数冒充身份」的通道）。同 id 只取一次，进程内缓存。
const _IMG_CACHE_MAX = 48
export const _IMG_CACHE = new Map()
export function loadAttach(id) {
  if (!_IMG_CACHE.has(id)) {
    if (_IMG_CACHE.size >= _IMG_CACHE_MAX) {
      const oldestKey = _IMG_CACHE.keys().next().value
      const oldestP = _IMG_CACHE.get(oldestKey)
      _IMG_CACHE.delete(oldestKey)
      Promise.resolve(oldestP).then((u) => { if (u) URL.revokeObjectURL(u) }).catch(() => {})
    }
    _IMG_CACHE.set(id, ky('/api/attach/' + id)
      .then((r) => (r.ok ? r.blob() : Promise.reject(new Error('HTTP ' + r.status))))
      .then((b) => URL.createObjectURL(b))
      .catch(() => { _IMG_CACHE.delete(id); return null }))
  }
  return _IMG_CACHE.get(id)
}
