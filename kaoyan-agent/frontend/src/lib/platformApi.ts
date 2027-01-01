// Strongly-typed client for the Java Control Plane (/api/v2/* -> 127.0.0.1:8090/api/*).
// Kept strictly isolated from legacy Python /api/* sessions during Strangler Fig migration.

export type WatchlistBucket = 'REACH' | 'MATCH' | 'SAFE'

export interface PlatformUser {
  id: number
  owner: string
  name: string
  role: 'USER' | 'VIP' | 'OPS' | 'SUPER_ADMIN'
}

export interface AuthResponse {
  accessToken: string
  expiresIn: number
  sessionId: string
  user: PlatformUser
}

export interface WatchlistItem {
  id: number
  bucket: WatchlistBucket
  school: string
  major_code: string
  major_name: string
  exam_year: number
  target_score: number | null
  note: string
  updated_at: string
}

export interface FeedbackTicketItem {
  id: string
  fb_type: string
  school: string | null
  major_code: string | null
  exam_year: number | null
  title: string
  status: string
  resolved_release: string | null
  created_at: string
  updated_at: string
}

export interface DeviceSessionItem {
  sid: string
  username: string
  ua: string
  ip: string
  created_at: string
  last_seen_at: string
  current: boolean
}

export interface LimitsSummary {
  tier: string
  limits: { ask_per_min: number; ask_per_day: number }
  usage: { asks_today: number; remaining_today: number }
}

const TOKEN_KEY = 'ky_platform_jwt'

function _looksLikeJwt(v: string): boolean {
  return Boolean(v && !v.startsWith('t:') && !v.startsWith('g1.') && !v.startsWith('d:') && v.split('.').length === 3)
}

export function getPlatformToken(): string {
  try {
    const direct = localStorage.getItem(TOKEN_KEY) || ''
    if (direct) return direct
    const shared = localStorage.getItem('ky_token') || ''
    return _looksLikeJwt(shared) ? shared : ''
  } catch {
    return ''
  }
}

export function setPlatformToken(token: string): void {
  try {
    if (token) {
      localStorage.setItem(TOKEN_KEY, token)
      const curMain = localStorage.getItem('ky_token') || ''
      if (!curMain || _looksLikeJwt(curMain)) {
        localStorage.setItem('ky_token', token)
      }
    } else {
      localStorage.removeItem(TOKEN_KEY)
    }
  } catch {
    // ignore storage errors
  }
}

export class ApiError extends Error {
  status: number
  code: string

  constructor(status: number, code: string, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
  }
}

let refreshInFlight: Promise<string> | null = null
let authEpoch = 0
const logoutListeners = new Set<() => void>()
const AUTH_CHANNEL_NAME = 'ky_platform_auth'
const authChannel: BroadcastChannel | null =
  typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel(AUTH_CHANNEL_NAME) : null

export function onPlatformAuthLogout(cb: () => void): () => void {
  logoutListeners.add(cb)
  return () => { logoutListeners.delete(cb) }
}

function notifyLogoutLocal(): void {
  authEpoch += 1
  setPlatformToken('')
  logoutListeners.forEach((cb) => {
    try { cb() } catch { /* ignore listener errors */ }
  })
}

if (authChannel) {
  authChannel.onmessage = (ev) => {
    if (ev?.data?.type === 'token' && typeof ev.data.token === 'string') {
      setPlatformToken(ev.data.token)
    } else if (ev?.data?.type === 'logout') {
      notifyLogoutLocal()
    }
  }
}

async function doRefreshFetch(epochAtStart: number): Promise<string> {
  try {
    const resp = await fetch('/api/v2/auth/refresh', {
      method: 'POST',
      credentials: 'include',
    })
    if (!resp.ok) return ''
    const data = await resp.json()
    if (authEpoch !== epochAtStart) {
      // F-R4-06: logout occurred while refresh was in flight; discard stale token.
      return ''
    }
    if (data && data.accessToken) {
      const next = String(data.accessToken)
      setPlatformToken(next)
      authChannel?.postMessage({ type: 'token', token: next })
      return next
    }
    return ''
  } catch {
    return ''
  }
}

async function tryRefresh(expiredToken: string): Promise<string> {
  if (refreshInFlight) return refreshInFlight
  const epochAtStart = authEpoch
  refreshInFlight = (async () => {
    try {
      const runWithCheck = async () => {
        if (authEpoch !== epochAtStart) return ''
        // Another tab may already have refreshed while we waited for the lock.
        const current = getPlatformToken()
        if (current && current !== expiredToken) {
          return current
        }
        return doRefreshFetch(epochAtStart)
      }
      if (typeof navigator !== 'undefined' && navigator.locks?.request) {
        return await navigator.locks.request('ky_platform_refresh', runWithCheck)
      }
      return await runWithCheck()
    } finally {
      refreshInFlight = null
    }
  })()
  return refreshInFlight
}

async function reqJson<T>(path: string, init: RequestInit = {}, allowRetry = true): Promise<T> {
  const tok = getPlatformToken()
  const headers: Record<string, string> = {
    ...(init.headers as Record<string, string> | undefined),
  }
  if (init.body && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json'
  }
  if (tok) {
    headers['Authorization'] = `Bearer ${tok}`
  }
  const resp = await fetch(`/api/v2${path}`, { ...init, headers, credentials: 'include' })
  if (resp.status === 401 && allowRetry && !path.startsWith('/auth/login') && !path.startsWith('/auth/refresh') && !path.startsWith('/auth/logout')) {
    const nextTok = await tryRefresh(tok)
    if (nextTok) {
      return reqJson<T>(path, init, false)
    }
  }
  const data = await resp.json().catch(() => ({}))
  if (!resp.ok) {
    const code = (data && data.code) ? String(data.code) : `HTTP_${resp.status}`
    const msg = (data && (data.message || data.detail)) || `请求失败 (${resp.status})`
    throw new ApiError(resp.status, code, String(msg))
  }
  return data as T
}

export async function tryRefreshPlatformToken(expiredToken: string): Promise<string> {
  return tryRefresh(expiredToken)
}

export const platformApi = {
  login: (username: string, password: string) =>
    reqJson<AuthResponse>('/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  register: (payload: { username: string; password: string; email?: string; inviteCode?: string }) =>
    reqJson<AuthResponse>('/auth/register', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  logout: async () => {
    // F-R4-06: advance authEpoch synchronously BEFORE network await so any in-flight refresh cannot resurrect the token.
    authEpoch += 1
    try {
      return await reqJson<{ ok: boolean }>('/auth/logout', { method: 'POST' }, false)
    } finally {
      setPlatformToken('')
      authChannel?.postMessage({ type: 'logout' })
    }
  },
  me: () => reqJson<{ owner: string; user_id: number; role: string; tier: string; sid: string }>('/auth/me'),
  limitsMe: () => reqJson<LimitsSummary>('/limits/me'),
  listWatchlist: () => reqJson<{ items: WatchlistItem[] }>('/watchlist'),
  upsertWatchlist: (payload: {
    bucket: WatchlistBucket
    school: string
    majorCode?: string
    majorName?: string
    examYear?: number
    targetScore?: number
    note?: string
    subscribeNotices?: boolean
  }) => reqJson<{ ok: boolean }>('/watchlist', { method: 'POST', body: JSON.stringify(payload) }),
  deleteWatchlist: (id: number) => reqJson<{ ok: boolean }>(`/watchlist/${id}`, { method: 'DELETE' }),
  myFeedback: () => reqJson<{ items: FeedbackTicketItem[] }>('/feedback/mine'),
  submitFeedback: (payload: {
    fbType: string
    school?: string
    majorCode?: string
    examYear?: number
    title: string
    summary?: string
  }) => reqJson<{ ok: boolean; ticket_id: string; status: string }>('/feedback', {
    method: 'POST',
    body: JSON.stringify(payload),
  }),
  listSessions: () => reqJson<{ items: DeviceSessionItem[] }>('/sessions'),
  kickSession: (sid: string) => reqJson<{ ok: boolean; revoked_sid: string }>(`/sessions/${encodeURIComponent(sid)}`, {
    method: 'DELETE',
  }),
}
