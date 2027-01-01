// R50 + R52 + REQ-1: 应用编排层——门禁/主对话/独立数据直查页(#/query)/分享页(#/s/).
import React, { useEffect, useMemo, useRef, useState, lazy, Suspense } from 'react'
import { Button, ConfigProvider, theme as antdTheme } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { Menu, Plus, GraduationCap, PanelLeftOpen, ArrowLeft, Database, Layers } from 'lucide-react'
import { ky, kyJson, fetchAuthConfig, _cid } from './lib/client'
import { triggerRipple } from './lib/ripple'
import { useIsMobile } from './hooks/useIsMobile'

const ChatPage = lazy(() => import('./components/ChatPage'))
const SharePage = lazy(() => import('./components/SharePage'))
const QueryPage = lazy(() => import('./Query.jsx'))
const AuthGateLazy = lazy(() => import('./authUi').then((m) => ({ default: m.AuthGate })))
const AuthModalLazy = lazy(() => import('./authUi').then((m) => ({ default: m.AuthModal })))
const PlatformHubLazy = lazy(() => import('./components/PlatformHub'))

// S3 + NEW-5：改为组件内按路由/空闲条件预热 ChatPage，避免 AuthGate 或分享/直查页白耗 941KB。

const BootFallback = () => (
  <div className="ky-boot">
    <div className="ky-boot-skel">
      <span className="ky-gate-brand"><GraduationCap size={24} className="ky-ic" /></span>
      <span className="ky-skel-bar" aria-hidden="true" />
    </div>
  </div>
)

export default function App() {
  const [dark, setDark] = useState(() => {
    try {
      const saved = localStorage.getItem('ky_theme')
      if (saved === 'dark') return true
      if (saved === 'light') return false
      return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches)
    } catch {
      return false
    }
  })
  const [hash, setHash] = useState(location.hash)
  const [mobOpen, setMobOpen] = useState(false)      // R33：侧栏开关上提到顶栏
  const [sideCollapsed, setSideCollapsed] = useState(false)  // 桌面端侧栏收起/展开
  const [title, setTitle] = useState('')             // R35：会话标题上提到顶栏
  const [gate, setGate] = useState(null)             // R43：null=探测中 / true=需选择 / false=可进
  const [authOpen, setAuthOpen] = useState(false)    // R43：登录/注册弹窗
  const [authTab, setAuthTab] = useState('login')    // R46：顶栏两入口各开各的 tab
  const [hubOpen, setHubOpen] = useState(false)      // Java 控制面工作台（志愿/反馈/设备）
  const openAuth = (tab = 'login') => { setAuthTab(tab); setAuthOpen(true) }
  const isMobile = useIsMobile()
  const chatApi = useRef(null)
  const cid = _cid()
  const deviceId = cid.startsWith('d:') ? cid.slice(2) : ''
  const logged = !!localStorage.getItem('ky_token')
  const [tier, setTier] = useState(localStorage.getItem('ky_tier')
    || (logged ? 'user' : 'guest'))
  const [limitsInfo, setLimitsInfo] = useState(null)
  const [isEmpty, setIsEmpty] = useState(true)
  const isQueryPage = hash === '#/query' || hash.startsWith('#/query?')

  const antdThemeCfg = useMemo(() => ({
    algorithm: dark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
    token: {
      fontSize: 14,
      borderRadius: 10,
      fontFamily: 'var(--ky-font-sans)',
      colorPrimary: dark ? '#639BE0' : '#24528A',
      colorBgBase: dark ? '#1A1A19' : '#FAF9F5',
      colorBgContainer: dark ? '#232321' : '#FFFFFF',
      colorBgElevated: dark ? '#282825' : '#FFFFFF',
      colorBorder: dark ? '#2F2E2B' : '#E6E2D8',
      colorBorderSecondary: dark ? '#292825' : '#EDEAE1',
      colorText: dark ? '#F2EFE9' : '#1A1A19',
      colorTextSecondary: dark ? '#B0ACA3' : '#57554F',
    },
  }), [dark])

  const openQueryPage = () => {
    if (!isQueryPage) location.hash = '#/query'
  }
  const backToChat = () => {
    if (isQueryPage) location.hash = ''
  }

  useEffect(() => {
    const mode = dark ? 'dark' : 'light'
    document.documentElement.dataset.theme = mode
    try { localStorage.setItem('ky_theme', mode) } catch {}
  }, [dark])
  useEffect(() => {
    if (gate !== false) return undefined
    let alive = true
    ky('/api/limits/me').then(r => r.json()).then((j) => {
      if (!alive) return
      setLimitsInfo(j)
      const t = j.tier || 'guest'
      setTier(t)
      localStorage.setItem('ky_tier', t)
    }).catch(() => {})
    return () => { alive = false }
  }, [gate, logged])
  useEffect(() => {
    const fn = () => setHash(location.hash)
    window.addEventListener('hashchange', fn)
    return () => window.removeEventListener('hashchange', fn)
  }, [])
  useEffect(() => {
    if (gate !== false && !logged) return undefined
    if (isQueryPage || hash.startsWith('#/s/')) return undefined
    const warm = () => { import('./components/ChatPage').catch(() => {}) }
    if (typeof window.requestIdleCallback === 'function') {
      const id = window.requestIdleCallback(warm, { timeout: 1500 })
      return () => window.cancelIdleCallback?.(id)
    }
    const t = setTimeout(warm, 200)
    return () => clearTimeout(t)
  }, [gate, logged, isQueryPage, hash])
  useEffect(() => {
    let alive = true
    const hasToken = !!localStorage.getItem('ky_token')
    const guest = sessionStorage.getItem('ky_gate') === 'guest'
    const authCheck = hasToken
      ? ky('/api/auth/me').then((r) => (r.ok ? r.json().catch(() => null) : (r.status === 401 ? { __expired: true } : null))).catch(() => null)
      : Promise.resolve(null)
    Promise.all([fetchAuthConfig(), authCheck]).then(([j, me]) => {
      if (!alive) return
      const allowGuest = j?.allow_guest === true
      if (!allowGuest && guest) sessionStorage.removeItem('ky_gate')
      let tokenValid = hasToken
      if (hasToken && me?.__expired) {
        localStorage.removeItem('ky_token')
        localStorage.removeItem('ky_name')
        localStorage.removeItem('ky_tier')
        tokenValid = false
      } else if (me && !me.__expired) {
        const t = me.tier || me.role || 'user'
        setTier(t)
        localStorage.setItem('ky_tier', t)
        if (me.name) localStorage.setItem('ky_name', me.name)
      }
      const canEnter = tokenValid || (allowGuest && guest)
      setGate(j?.gate === false ? false : !canEnter)
    }).catch(() => {
      if (alive) setGate(!hasToken)
    })
    return () => { alive = false }
  }, [])
  if (hash.startsWith('#/s/')) {
    return (
      <ConfigProvider locale={zhCN} theme={antdThemeCfg}>
        <Suspense fallback={<BootFallback />}>
          <SharePage />
        </Suspense>
      </ConfigProvider>
    )
  }
  return (
    <ConfigProvider locale={zhCN} theme={antdThemeCfg}>
      {gate === null ? (
        <BootFallback />
      ) : gate ? (
        <Suspense fallback={<BootFallback />}>
          <AuthGateLazy deviceId={deviceId}
                        onGuest={() => { sessionStorage.setItem('ky_gate', 'guest'); setGate(false) }} />
        </Suspense>
      ) : (
      <>
      <div className={`ky-app ${sideCollapsed && !isMobile ? 'ky-app-side-collapsed' : ''} ${isQueryPage ? 'ky-app-query' : ''}`}>
        {isQueryPage ? (
          <div className="ky-query-page">
            <header className="ky-query-topbar">
              <div className="ky-query-topbar-left">
                <Button type="text" className="ky-query-back" icon={<ArrowLeft size={16} className="ky-ic" />}
                        onClick={backToChat}>
                  返回对话
                </Button>
                <span className="ky-query-page-title">
                  <Database size={16} className="ky-ic" />
                  <span>多维数据直查</span>
                </span>
              </div>
              <div className="ky-topbar-actions">
                <button type="button" className="ky-topbar-login ky-ripple-host"
                        onClick={(e) => { triggerRipple(e); setHubOpen(true) }}>
                  <Layers size={14} style={{ marginRight: 4, verticalAlign: -2 }} />工作台
                </button>
                {!logged && (
                  <>
                    <button type="button" className="ky-topbar-login ky-ripple-host"
                            onClick={(e) => { triggerRipple(e); openAuth('login') }}>登录</button>
                    <button type="button" className="ky-topbar-signup ky-ripple-host"
                            onClick={(e) => { triggerRipple(e); openAuth('register') }}>免费注册</button>
                  </>
                )}
              </div>
            </header>
            <main className="ky-query-page-body">
              <Suspense fallback={<div className="ky-hint">加载数据直查页面…</div>}>
                <QueryPage onAskCompare={(prompt) => {
                  backToChat()
                  setTimeout(() => chatApi.current?.ask?.(prompt), 30)
                }} />
              </Suspense>
            </main>
          </div>
        ) : (
          <>
            <header className={`ky-topbar ${isEmpty ? 'is-empty' : ''}`}>
              <button type="button" className="ky-mbtn" onClick={() => setMobOpen(o => !o)}
                      title="会话列表" aria-label="会话列表">
                <Menu size={18} className="ky-ic" />
              </button>
              {sideCollapsed && !isMobile && (
                <button type="button" className="ky-desk-open-side"
                        onClick={() => setSideCollapsed(false)}
                        title="展开侧栏" aria-label="展开侧栏">
                  <PanelLeftOpen size={17} className="ky-ic" />
                </button>
              )}
              {!isEmpty && (
                <button type="button" className="ky-topbar-title" title="重命名当前会话"
                        onClick={() => chatApi.current?.renameTitle()}>
                  {title || '新对话'}
                </button>
              )}
              <div className="ky-topbar-actions">
                <button type="button" className="ky-topbar-login ky-ripple-host"
                        onClick={(e) => { triggerRipple(e); setHubOpen(true) }}>
                  <Layers size={14} style={{ marginRight: 4, verticalAlign: -2 }} />工作台
                </button>
                {!logged && (
                  <>
                    <button type="button" className="ky-topbar-login ky-ripple-host"
                            onClick={(e) => { triggerRipple(e); openAuth('login') }}>登录</button>
                    <button type="button" className="ky-topbar-signup ky-ripple-host"
                            onClick={(e) => { triggerRipple(e); openAuth('register') }}>免费注册</button>
                  </>
                )}
                {!isEmpty && (
                  <Button className="ky-topbar-new ky-ripple-host" title="新对话" aria-label="新对话"
                          onClick={(e) => { triggerRipple(e); chatApi.current?.newChat(); setMobOpen(false) }}>
                    <Plus size={17} className="ky-ic" />
                  </Button>
                )}
              </div>
            </header>
          </>
        )}
        <div className={isQueryPage ? 'ky-chat-hidden' : 'ky-chat-wrap'}>
          <Suspense fallback={<BootFallback />}>
            <ChatPage dark={dark} setDark={setDark} mobOpen={mobOpen} setMobOpen={setMobOpen}
                      sideCollapsed={sideCollapsed} setSideCollapsed={setSideCollapsed}
                      apiRef={chatApi} onTitle={setTitle} onOpenQuery={openQueryPage}
                      onOpenAuth={openAuth} tier={tier}
                      limitsInfo={limitsInfo} onEmptyChange={setIsEmpty} />
          </Suspense>
        </div>
      </div>
      {authOpen && (
        <Suspense fallback={null}>
          <AuthModalLazy open={authOpen} deviceId={deviceId} initialTab={authTab}
                         onClose={() => setAuthOpen(false)} />
        </Suspense>
      )}
      {hubOpen && (
        <Suspense fallback={null}>
          <PlatformHubLazy open={hubOpen} onClose={() => setHubOpen(false)} />
        </Suspense>
      )}
      </>
      )}
    </ConfigProvider>
  )
}
