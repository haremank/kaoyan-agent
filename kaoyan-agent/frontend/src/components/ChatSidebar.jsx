import React from 'react'
import { Input, Popover, Dropdown } from 'antd'
import {
  Plus, Database, MessageSquare, Settings, MoreHorizontal, SlidersHorizontal,
  GraduationCap, Search, PanelLeftClose, Calendar, Snowflake,
  ChevronRight, Sparkles, User, HelpCircle, LogOut, Gift, MessageSquarePlus,
} from 'lucide-react'
import { triggerRipple } from '../lib/ripple'
import { _initials } from '../lib/constants'
import SubscriptionPanel from './SubscriptionPanel'

const ChatSidebar = React.memo(function ChatSidebar({
  mobOpen,
  setMobOpen,
  sideCollapsed,
  setSideCollapsed,
  isMobile,
  searchOpen,
  setSearchOpen,
  searchRef,
  kw,
  setKw,
  newChat,
  onOpenQuery,
  openBustRadar,
  setCalendarOpen,
  setFeedbackOpen,
  setSurveyOpen,
  surveyClaimed,
  onPickSub,
  authName,
  onOpenAuth,
  threads,
  activeThreadId,
  loading,
  openThread,
  renameThread,
  delThread,
  accountMenuOpen,
  setAccountMenuOpen,
  setSec,
  setPanelOpen,
  tier,
  doLogout,
}) {
  const openSettingsTab = (tab) => {
    setAccountMenuOpen(false)
    setSec(tab)
    setPanelOpen(true)
    setMobOpen(false)
  }
  const tierText = authName
    ? (tier === 'vip' ? 'VIP' : tier === 'admin' ? '管理员' : '免费版')
    : '未登录'

  const menuContent = (
    <div className="ky-account-menu" data-testid="account-menu">
      <button type="button" className="ky-acct-head" onClick={() => openSettingsTab('profile')}>
        <span className="ky-user-avatar">{_initials(authName || '游客')}</span>
        <span className="ky-user-meta">
          <span className="ky-user-name">{authName || '游客'}</span>
          <span className="ky-user-tier">{tierText}</span>
        </span>
        <ChevronRight size={15} className="ky-acct-tail ky-ic" />
      </button>
      <div className="ky-acct-sep" />
      <button type="button" className="ky-acct-item" onClick={() => openSettingsTab('plan')}>
        <Sparkles size={16} className="ky-ic" />
        <span>升级订阅套餐</span>
      </button>
      <button type="button" className="ky-acct-item" onClick={() => openSettingsTab('personal')}>
        <SlidersHorizontal size={16} className="ky-ic" />
        <span>个性化</span>
      </button>
      <button type="button" className="ky-acct-item" onClick={() => openSettingsTab('profile')}>
        <User size={16} className="ky-ic" />
        <span>个人资料</span>
      </button>
      <button type="button" className="ky-acct-item is-highlight" onClick={() => openSettingsTab('general')}>
        <Settings size={16} className="ky-ic" />
        <span>设置</span>
      </button>
      <div className="ky-acct-sep" />
      <button type="button" className="ky-acct-item" onClick={() => openSettingsTab('help')}>
        <HelpCircle size={16} className="ky-ic" />
        <span>帮助</span>
        <ChevronRight size={14} className="ky-acct-tail ky-ic" />
      </button>
      {authName ? (
        <button type="button" className="ky-acct-item is-muted" onClick={() => { setAccountMenuOpen(false); doLogout() }}>
          <LogOut size={16} className="ky-ic" />
          <span>退出登录</span>
        </button>
      ) : (
        <button type="button" className="ky-acct-item" onClick={() => { setAccountMenuOpen(false); setMobOpen(false); onOpenAuth?.() }}>
          <LogOut size={16} className="ky-ic" />
          <span>登录 / 注册</span>
        </button>
      )}
    </div>
  )

  return (
    <aside className={`ky-sidebar ${mobOpen ? 'ky-sidebar-open' : ''} ${sideCollapsed && !isMobile ? 'ky-sidebar-collapsed' : ''}`}>
      <div className="ky-side-brand">
        <span className="ky-side-logo"><GraduationCap size={18} className="ky-ic" /></span>
        <span className="ky-side-brandname">考研问答</span>
        <div className="ky-side-head-actions">
          <button
            type="button"
            className={`ky-side-head-btn ${searchOpen || kw.trim() ? 'is-active' : ''}`}
            title="搜索会话内容 (Ctrl+K)"
            aria-label="搜索会话内容"
            aria-expanded={searchOpen || !!kw.trim()}
            onClick={() => {
              if (searchOpen && !kw.trim()) {
                setSearchOpen(false)
              } else {
                setSearchOpen(true)
                setTimeout(() => searchRef.current?.focus?.(), 40)
              }
            }}
          >
            <Search size={16} className="ky-ic" />
          </button>
          <button
            type="button"
            className="ky-side-head-btn"
            title="收起侧栏"
            aria-label="收起侧栏"
            onClick={() => {
              if (isMobile) setMobOpen(false)
              else if (setSideCollapsed) setSideCollapsed(true)
            }}
          >
            <PanelLeftClose size={16} className="ky-ic" />
          </button>
        </div>
      </div>
      {(searchOpen || kw.trim()) && (
        <div className="ky-thread-search-wrap">
          <Input
            size="small"
            className="ky-thread-search"
            placeholder="搜索会话标题或聊天内容…"
            ref={searchRef}
            value={kw}
            onChange={(e) => setKw(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                setKw('')
                setSearchOpen(false)
              }
            }}
            allowClear
          />
        </div>
      )}
      <div className="ky-side-section-label">工作台</div>
      <nav className="ky-side-nav" aria-label="主导航">
        <button type="button" className="ky-side-item ky-new-chat ky-ripple-host" onClick={(e) => { triggerRipple(e); newChat(); setMobOpen(false) }}>
          <span className="ky-side-ic"><Plus size={15} className="ky-ic" /></span>
          <span>新对话</span>
        </button>
        <button type="button" className="ky-side-item" onClick={() => { if (onOpenQuery) onOpenQuery(); setMobOpen(false) }}>
          <span className="ky-side-ic"><Database size={15} className="ky-ic" /></span>
          <span>多维数据直查</span>
          <ChevronRight size={13} className="ky-side-tail ky-ic" aria-hidden="true" />
        </button>
        <button type="button" className="ky-side-item" data-testid="nav-bust-radar-btn" onClick={() => { openBustRadar({ mode: 'bust', exam408: false }); setMobOpen(false) }}>
          <span className="ky-side-ic"><Snowflake size={15} className="ky-ic" /></span>
          <span>2027 爆冷查询</span>
        </button>
        <button type="button" className="ky-side-item" data-testid="nav-calendar-btn" onClick={() => { setCalendarOpen(true); setMobOpen(false) }}>
          <span className="ky-side-ic"><Calendar size={15} className="ky-ic" /></span>
          <span>考研备考日历</span>
        </button>
        <button type="button" className="ky-side-item" data-testid="nav-feedback-btn" onClick={() => { setFeedbackOpen(true); setMobOpen(false) }}>
          <span className="ky-side-ic"><MessageSquarePlus size={15} className="ky-ic" /></span>
          <span>问题反馈 / 纠错</span>
        </button>
        <button type="button" className="ky-side-item" data-testid="nav-survey-btn" onClick={() => { setSurveyOpen(true); setMobOpen(false) }}>
          <span className="ky-side-ic"><Gift size={15} className="ky-ic" /></span>
          <span>{surveyClaimed ? '有奖问卷 (已领)' : '有奖问卷 · 领+30/日'}</span>
        </button>
      </nav>
      <div className="ky-side-section-label">关注动态</div>
      <div className="ky-side-subnav">
        <SubscriptionPanel onPick={onPickSub} />
      </div>
      <div className="ky-side-section-label ky-side-section-threads">最近会话</div>
      {!authName && (
        <div className="ky-side-guest-note">
          <span>本地+云端暂存（最多 30 组）</span>
          <button type="button" onClick={() => { setMobOpen(false); onOpenAuth?.('register') }}>
            转正同步
          </button>
        </div>
      )}
      <div className="ky-thread-list">
        {threads.map((t) => {
          const isLive = !!(t.streaming || (loading && t.thread_id === activeThreadId))
          return (
            <div
              key={t.thread_id}
              className={`ky-thread ${t.thread_id === activeThreadId ? 'ky-thread-active' : ''}`}
              onClick={() => { openThread(t.thread_id); setMobOpen(false) }}
            >
              <span className="ky-thread-main">
                <span className="ky-thread-title">
                  {isLive && <span className="ky-thread-live-dot" title="正在生成" aria-label="正在生成" />}
                  {t.title}
                </span>
                {kw.trim() && t.match_snippet && (
                  <span className="ky-thread-snippet">{t.match_snippet}</span>
                )}
              </span>
              <span className="ky-thread-morewrap" onClick={(e) => e.stopPropagation()}>
                <Dropdown
                  trigger={['click']}
                  placement="bottomRight"
                  menu={{
                    items: [
                      { key: 'rename', label: '重命名', onClick: () => renameThread(t) },
                      { type: 'divider' },
                      { key: 'del', label: '删除', danger: true, onClick: () => delThread(t.thread_id) },
                    ],
                  }}
                >
                  <button type="button" className="ky-thread-more" title="更多" aria-label={`更多：${t.title || ''}`}>
                    <MoreHorizontal size={15} className="ky-ic" />
                  </button>
                </Dropdown>
              </span>
            </div>
          )
        })}
        {!threads.length && (
          <div className="ky-thread-empty">
            <MessageSquare size={18} className="ky-ic ky-thread-empty-ic" aria-hidden="true" />
            <div className="ky-thread-empty-title">{kw.trim() ? '没有匹配的会话' : '暂无历史会话'}</div>
            {!kw.trim() && (
              <div className="ky-thread-empty-sub">开始提问后，对话将按最近顺序归档于此</div>
            )}
          </div>
        )}
      </div>
      <div className="ky-sidebar-foot">
        <div className="ky-side-foot-row">
          <Popover
            open={accountMenuOpen}
            onOpenChange={setAccountMenuOpen}
            trigger="click"
            placement="topLeft"
            arrow={false}
            overlayClassName="ky-acct-pop"
            content={menuContent}
          >
            <button type="button" className="ky-side-user" data-testid="sidebar-account-btn" title="账号与设置菜单" aria-label="账号与设置菜单">
              <span className="ky-user-avatar">{_initials(authName || '游客')}</span>
              <span className="ky-user-meta">
                <span className="ky-user-name">{authName || '游客'}</span>
                <span className="ky-user-tier">{tierText}</span>
              </span>
            </button>
          </Popover>
          {authName ? (
            <button type="button" className="ky-upgrade-pill" onClick={() => openSettingsTab('plan')}>
              {tier === 'vip' || tier === 'admin' ? '套餐详情' : '升级订阅'}
            </button>
          ) : (
            <button type="button" className="ky-upgrade-pill" onClick={() => { setMobOpen(false); onOpenAuth?.() }}>
              登录
            </button>
          )}
        </div>
      </div>
    </aside>
  )
})

export default ChatSidebar
