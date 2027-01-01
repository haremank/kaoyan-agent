// FEAT-20261125-02 + R52：可切换人机验证容器（Turnstile 预加载/防假死降级 + 会话级降级记忆 + ALTCHA 兜底）
import React, { useEffect, useRef, useState } from 'react'
import AltchaWidget from './AltchaWidget'

const TS_SCRIPT_SRC = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit'
const FALLBACK_KEY = 'ky_captcha_fallback'

export function preloadTurnstileScript(timeoutMs = 5500) {
  if (typeof window === 'undefined') return Promise.reject(new Error('no-window'))
  if (window.turnstile && typeof window.turnstile.render === 'function') {
    return Promise.resolve(window.turnstile)
  }
  if (window.__kyTurnstilePromise) return window.__kyTurnstilePromise
  window.__kyTurnstilePromise = new Promise((resolve, reject) => {
    const existing = document.querySelector(`script[src^="https://challenges.cloudflare.com/turnstile/"]`)
    if (existing && window.turnstile) {
      resolve(window.turnstile)
      return
    }
    const timer = setTimeout(() => {
      window.__kyTurnstilePromise = null
      reject(new Error('turnstile-timeout'))
    }, timeoutMs)
    const s = existing || document.createElement('script')
    const onLoad = () => {
      clearTimeout(timer)
      if (window.turnstile) resolve(window.turnstile)
      else {
        window.__kyTurnstilePromise = null
        reject(new Error('turnstile-missing'))
      }
    }
    const onError = () => {
      clearTimeout(timer)
      window.__kyTurnstilePromise = null
      reject(new Error('turnstile-error'))
    }
    s.addEventListener('load', onLoad, { once: true })
    s.addEventListener('error', onError, { once: true })
    if (!existing) {
      s.src = TS_SCRIPT_SRC
      s.async = true
      s.defer = true
      document.head.appendChild(s)
    }
  })
  return window.__kyTurnstilePromise
}

export default function CaptchaWidget({ authConfig, onChange, resetKey = 0, action = '' }) {
  const cap = authConfig?.captcha || {}
  const useTurnstile = cap.provider === 'turnstile' && Boolean(cap.site_key)
  const [degraded, setDegraded] = useState(() => {
    try { return sessionStorage.getItem(FALLBACK_KEY) === 'altcha' } catch { return false }
  })
  const [tsStatus, setTsStatus] = useState('loading') // loading | rendered | verified | error
  const [tsHint, setTsHint] = useState('正在连接 Cloudflare 安全验证…')
  const boxRef = useRef(null)
  const widgetIdRef = useRef(null)
  const onChangeRef = useRef(onChange)
  onChangeRef.current = onChange

  const switchToAltcha = (remember = true) => {
    if (remember) {
      try { sessionStorage.setItem(FALLBACK_KEY, 'altcha') } catch { /* 忽略 */ }
    }
    onChangeRef.current?.('')
    setTsStatus('error')
    setDegraded(true)
  }

  useEffect(() => {
    let memFallback = false
    try { memFallback = sessionStorage.getItem(FALLBACK_KEY) === 'altcha' } catch { /* 忽略 */ }
    setDegraded(memFallback)
  }, [cap.provider, cap.site_key])

  useEffect(() => {
    if (!useTurnstile || degraded) return undefined
    let alive = true
    let renderGuard = null
    setTsStatus('loading')
    setTsHint('正在连接 Cloudflare 安全验证…')
    onChangeRef.current?.('')

    preloadTurnstileScript()
      .then((ts) => {
        if (!alive || !boxRef.current) return
        try {
          if (widgetIdRef.current != null && ts.remove) {
            ts.remove(widgetIdRef.current)
            widgetIdRef.current = null
          }
          boxRef.current.innerHTML = ''
          let interactingOrDone = false
          // 渲染就绪超时守卫：仅监控 iframe 是否挂载并进入可用态，绝不在用户交互半途强行卸载
          renderGuard = setTimeout(() => {
            if (!alive || interactingOrDone) return
            // 不再仅凭 !querySelector('iframe') 误判降级（closed Shadow DOM 会误报）；
            // 仅在仍处于 loading 态且未挂载子节点时提示切换，真正失败走 error-callback
            if (!boxRef.current?.hasChildNodes()) {
              switchToAltcha(true)
            }
          }, 8000)

          widgetIdRef.current = ts.render(boxRef.current, {
            sitekey: cap.site_key,
            ...(action ? { action } : {}),
            theme: document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light',
            retry: 'auto',
            'retry-interval': 3000,
            callback: (tok) => {
              if (!alive) return
              interactingOrDone = true
              clearTimeout(renderGuard)
              setTsStatus(tok ? 'verified' : 'rendered')
              onChangeRef.current?.(tok ? `turnstile:${tok}` : '')
            },
            'before-interactive-callback': () => {
              if (!alive) return
              interactingOrDone = true
              clearTimeout(renderGuard)
              setTsStatus('rendered')
              setTsHint('请在上方完成安全验证')
            },
            'timeout-callback': () => {
              if (!alive) return
              onChangeRef.current?.('')
              setTsHint('验证已超时，可点击重试或切到备用验证')
            },
            'expired-callback': () => {
              if (!alive) return
              onChangeRef.current?.('')
              setTsStatus('rendered')
            },
            'error-callback': () => {
              if (!alive) return
              clearTimeout(renderGuard)
              switchToAltcha(true)
            },
          })
          setTsStatus('rendered')
        } catch {
          if (alive) {
            clearTimeout(renderGuard)
            switchToAltcha(true)
          }
        }
      })
      .catch(() => {
        if (!alive) return
        clearTimeout(renderGuard)
        switchToAltcha(true)
      })
    return () => {
      alive = false
      clearTimeout(renderGuard)
      if (widgetIdRef.current != null && window.turnstile?.remove) {
        try { window.turnstile.remove(widgetIdRef.current) } catch {}
        widgetIdRef.current = null
      }
    }
  }, [useTurnstile, cap.site_key, degraded])

  useEffect(() => {
    if (!useTurnstile || degraded || resetKey <= 0) return
    onChangeRef.current?.('')
    setTsStatus('rendered')
    if (widgetIdRef.current != null && window.turnstile?.reset) {
      try { window.turnstile.reset(widgetIdRef.current) } catch {}
    }
  }, [resetKey, useTurnstile, degraded])

  if (!useTurnstile || degraded) {
    return (
      <div>
        {degraded ? (
          <div className="ky-turnstile-bar" style={{ marginTop: 0, marginBottom: 4 }}>
            <span>已启用本地极速安全验证</span>
            {useTurnstile && (
              <button
                type="button"
                className="ky-turnstile-switch"
                onClick={() => {
                  try { sessionStorage.removeItem(FALLBACK_KEY) } catch { /* 忽略 */ }
                  setDegraded(false)
                }}
              >
                切回 Cloudflare
              </button>
            )}
          </div>
        ) : null}
        <AltchaWidget
          autoStart={degraded}
          resetKey={resetKey}
          onChange={(v) => onChangeRef.current?.(v ? `altcha:${v}` : '')}
        />
      </div>
    )
  }

  return (
    <div className="ky-turnstile-wrap">
      <div ref={boxRef} />
      {tsStatus !== 'verified' && (
        <div className="ky-turnstile-bar">
          <span>{tsStatus === 'loading' ? tsHint : '加载卡顿？可切换本地验证'}</span>
          <button
            type="button"
            className="ky-turnstile-switch"
            onClick={() => switchToAltcha(true)}
          >
            切到备用验证
          </button>
        </div>
      )}
    </div>
  )
}
