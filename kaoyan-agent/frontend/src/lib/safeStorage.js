// Safe localStorage helpers (QuotaExceeded / Private mode / SSR resilient).
export function safeStorageGet(key, fallback = '') {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return fallback
    const val = window.localStorage.getItem(key)
    return val === null ? fallback : val
  } catch {
    return fallback
  }
}

export function safeStorageSet(key, value) {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return false
    window.localStorage.setItem(key, String(value))
    return true
  } catch {
    return false
  }
}

export function safeStorageRemove(key) {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return false
    window.localStorage.removeItem(key)
    return true
  } catch {
    return false
  }
}
