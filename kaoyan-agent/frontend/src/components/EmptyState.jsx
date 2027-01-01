// R50 + R52 + V3: 新对话首屏（Warm Editorial Hero + 两段式中心输入舱 + 轻卡片示例 + 2027 爆冷速查面板）
import React, { useEffect, useState } from 'react'
import { GraduationCap, Search, Compass, Sparkles, TrendingUp, GitCompareArrows, Snowflake, ChevronRight } from 'lucide-react'
import { triggerRipple } from '../lib/ripple'
import { ky } from '../lib/client'

// 首页 5 大核心路径快捷卡：院校直查对比 / MCDA 推荐 / 前沿动态(新开与改考) / 分数线预测 / 概念政策对比
const QUICK_ASKS = [
  { text: '华中科技大学 081200 2026 复试线', tag: '精准查库', icon: Search },
  { text: '我考340分，想考陕西的计算机全日制，帮我推荐几所冲稳保院校', tag: 'MCDA 推荐', icon: Compass },
  { text: '2027 计算机有哪些院校新开专业或初试科目改考 408', tag: '前沿动态', icon: Sparkles },
  { text: '预测华中科技大学 081200 2027 复试线区间', tag: '趋势预测', icon: TrendingUp },
  { text: '帮我对比 408 和自命题招生差异', tag: '概念对比', icon: GitCompareArrows },
]

const BUST_SCOPES = [
  { key: 'all', label: '全站', params: { mode: 'bust', limit: '4', exclude_abstain: 'true', exclude_swap: 'true', exclude_suspect: 'true' }, radar: { mode: 'bust', exam408: false, tier: '' } },
  { key: '985', label: '985', params: { mode: 'bust', tier: '985', limit: '4', exclude_abstain: 'true', exclude_swap: 'true', exclude_suspect: 'true' }, radar: { mode: 'bust', exam408: false, tier: '985' } },
  { key: '408', label: '408', params: { mode: 'bust', exam_408: 'true', limit: '4', exclude_abstain: 'true', exclude_swap: 'true', exclude_suspect: 'true' }, radar: { mode: 'bust', exam408: true, tier: '' } },
  { key: 'cs', label: '08工学', params: { mode: 'bust', major_prefix: '08', limit: '4', exclude_abstain: 'true', exclude_swap: 'true', exclude_suspect: 'true' }, radar: { mode: 'bust', exam408: false, majorPrefix: '08', tier: '' } },
]

function BustQuickPanel({ onPick, onOpenRadar }) {
  const [scopeKey, setScopeKey] = useState('408')
  const [items, setItems] = useState([])
  const [total, setTotal] = useState(0)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(false)

  const activeScope = BUST_SCOPES.find((s) => s.key === scopeKey) || BUST_SCOPES[0]

  useEffect(() => {
    let alive = true
    const ac = new AbortController()
    setBusy(true)
    setErr(false)
    const qs = new URLSearchParams(activeScope.params).toString()
    ky(`/api/forecast/rankings?${qs}`, { signal: ac.signal })
      .then(async (r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`)
        return r.json()
      })
      .then((j) => {
        if (!alive) return
        setItems((j?.items || []).slice(0, 4))
        setTotal(Number(j?.total_matched || 0))
      })
      .catch((e) => {
        if (!alive || e?.name === 'AbortError') return
        setErr(true)
        setItems([])
        setTotal(0)
      })
      .finally(() => { if (alive) setBusy(false) })
    return () => { alive = false; ac.abort() }
  }, [scopeKey, activeScope])

  return (
    <section className="ky-bust-card" data-testid="home-bust-panel" aria-label="2027 爆冷查询">
      <div className="ky-bust-head">
        <div className="ky-bust-title-wrap">
          <span className="ky-bust-ic" aria-hidden="true"><Snowflake size={14} className="ky-ic" /></span>
          <span className="ky-bust-title">2027 真爆冷查询（破常态下沿）</span>
          {total > 0 && <span className="ky-bust-count">已滤除回归均值/口径异常 · 命中 {total.toLocaleString()} 个</span>}
        </div>
        <div className="ky-bust-controls">
          <div className="ky-bust-tabs" role="tablist" aria-label="爆冷筛选维度">
            {BUST_SCOPES.map((s) => (
              <button
                key={s.key}
                type="button"
                role="tab"
                aria-selected={scopeKey === s.key}
                className={`ky-bust-tab ${scopeKey === s.key ? 'is-active' : ''}`}
                onClick={() => setScopeKey(s.key)}
              >
                {s.label}
              </button>
            ))}
          </div>
          {onOpenRadar && (
            <button
              type="button"
              className="ky-bust-more"
              data-testid="home-bust-open-radar"
              onClick={() => onOpenRadar(activeScope.radar)}
            >
              <span>完整榜单</span>
              <ChevronRight size={13} className="ky-ic" aria-hidden="true" />
            </button>
          )}
        </div>
      </div>

      {busy && !items.length ? (
        <div className="ky-bust-grid">
          {[0, 1, 2, 3].map((k) => <div key={k} className="ky-bust-item is-skel" aria-hidden="true" />)}
        </div>
      ) : err ? (
        <div className="ky-bust-empty">爆冷榜单暂不可用，点击右上角「完整榜单」重试或直接提问。</div>
      ) : !items.length ? (
        <div className="ky-bust-empty">当前筛选下暂无命中院校，可切换维度查看。</div>
      ) : (
        <div className="ky-bust-grid">
          {items.map((r) => {
            const pct = r.p_bust != null ? Math.round(Number(r.p_bust) * 1000) / 10 : null
            const tierTag = (r.school_tiers || []).find((t) => t === '985' || t === '211' || t === '双一流') || `${r.nat_line_region}区`
            const prompt = `分析 ${r.school_name} ${r.major_code} ${r.major_name || ''} 2027 爆冷可能性与复试线预测区间`
            return (
              <button
                key={`${r.university_id}-${r.major_code}-${r.subject_scheme}`}
                type="button"
                className="ky-bust-item ky-ripple-host"
                data-testid="home-bust-item"
                onClick={(e) => {
                  triggerRipple(e)
                  onPick(prompt)
                }}
              >
                <div className="ky-bust-item-top">
                  <span className="ky-bust-school">{r.school_name}</span>
                  <span className="ky-bust-pct">{pct != null ? `真爆冷 ${pct.toFixed(1)}%` : '待估'}</span>
                </div>
                <div className="ky-bust-major">
                  <span className="ky-bust-tag">{tierTag}</span>
                  {r.is_408 ? <span className="ky-bust-tag is-408">408</span> : null}
                  <span className="ky-bust-major-txt">{r.major_code} {r.major_name}</span>
                </div>
                <div className="ky-bust-bar-wrap" aria-hidden="true">
                  <span className="ky-bust-bar" style={{ width: `${Math.min(100, Math.max(6, pct || 0))}%` }} />
                </div>
                <div className="ky-bust-meta">
                  <span>{r.latest_raw_ref != null ? `${r.latest_raw_ref}→${r.raw_q50_ref ?? '—'}` : `中位 ${r.raw_q50_ref ?? '—'}`}</span>
                  <span className="ky-bust-meta-sep">·</span>
                  <span>{r.pred_delta != null ? `${r.pred_delta > 0 ? '+' : ''}${Math.round(r.pred_delta)}分` : `区间 ${r.raw_q10_ref ?? '—'}–${r.raw_q90_ref ?? '—'}`}</span>
                </div>
              </button>
            )
          })}
        </div>
      )}
    </section>
  )
}

function EmptyState({ onPick, onOpenRadar, composer }) {
  return (
    <div className="ky-empty">
      <div className="ky-empty-badge">
        <GraduationCap size={14} className="ky-ic" aria-hidden="true" />
        <span>1,108 所院校 · 溯源证据核验</span>
      </div>
      <h1 className="ky-empty-hi">我们先从哪里开始呢？</h1>
      <p className="ky-empty-sub">
        支持院校直查与对比、MCDA 择校推荐、2027 新开/改考追踪、爆冷查询与分数线区间预测，每个数字均可溯源核对。
      </p>
      <div className="ky-empty-composer">{composer}</div>
      <BustQuickPanel onPick={onPick} onOpenRadar={onOpenRadar} />
      <div className="ky-empty-chips">
        {QUICK_ASKS.map(({ text, tag, icon: Icon }) => (
          <button
            key={text}
            type="button"
            className="ky-chip-sug ky-ripple-host"
            onClick={(e) => {
              triggerRipple(e)
              onPick(text)
            }}
          >
            <Icon size={14} className="ky-ic" aria-hidden="true" />
            <span className="ky-chip-sug-body">
              <span className="ky-chip-sug-tag">{tag}</span>
              <span className="ky-chip-sug-text">{text}</span>
            </span>
          </button>
        ))}
      </div>
    </div>
  )
}

export default EmptyState
