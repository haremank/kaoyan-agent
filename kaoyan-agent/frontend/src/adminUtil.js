// 管理台共享小工具：token/请求封装、表单编码、数字与时间格式化。
export const TOKEN_KEY = 'ky_admin_token'
export const UNAUTH_EVENT = 'ky-admin-unauthorized'

// 审核 F05：外链仅允许 http(s)，拒绝 javascript:/data: 等协议。
export function safeHttpUrl(u) {
  const s = String(u || '').trim()
  return /^https?:\/\//i.test(s) ? s : ''
}

export function errText(e) {
  if (String(e.message) === '401') return '登录已失效，请重新登录'
  return String(e.message || e)
}

export async function api(path, opts = {}) {
  const token = sessionStorage.getItem(TOKEN_KEY) || ''
  const headers = { ...(opts.headers || {}) }
  if (token) headers['X-Admin-Token'] = token
  const r = await fetch(path, { ...opts, headers })
  if (r.status === 401) {
    sessionStorage.removeItem(TOKEN_KEY)
    // 审核 F06：统一通知页面回退登录态（登录接口本身的 401 无副作用）。
    if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
      window.dispatchEvent(new Event(UNAUTH_EVENT))
    }
    throw new Error('401')
  }
  if (!r.ok) {
    let detail = `HTTP ${r.status}`
    try { detail = (await r.json()).detail || detail } catch { /* 非 JSON */ }
    throw new Error(detail)
  }
  return r.json()
}

export function formBody(obj) {
  return new URLSearchParams(Object.fromEntries(
    Object.entries(obj).map(([k, v]) => [k, String(v ?? '')]))).toString()
}

export const pct = (v) => (v == null ? '—' : `${Math.round(v * 100)}%`)
export const num = (v) => (v == null ? '—' : Number(v).toLocaleString('zh-CN'))
export const fmtTime = (s) => {
  if (!s) return '—'
  const d = new Date(s)
  if (Number.isNaN(d.getTime())) return String(s).slice(5, 16).replace('T', ' ')
  return d.toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  })
}

export const TIER_LABEL = { guest: '游客', user: '普通用户', vip: 'VIP', admin: '管理员', ip: 'IP 兜底' }
export const TIER_COLOR = { guest: 'default', user: 'blue', vip: 'gold', admin: 'purple', ip: 'orange' }
