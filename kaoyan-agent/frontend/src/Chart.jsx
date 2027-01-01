// R25 + R52：图表卡拆成独立模块（动画增强 / KPI 计数 / 高清 PNG 导出 / 全屏对比）。
import { memo, useEffect, useId, useMemo, useRef, useState } from 'react'
import { BarChart3, Table2, Download, Maximize2, X } from 'lucide-react'
import EChartsBox from './components/EChartsBox'
import { triggerRipple } from './lib/ripple'
import * as echarts from 'echarts/core'
import { LineChart, RadarChart, BarChart, ScatterChart, PieChart } from 'echarts/charts'
import {
  GridComponent,
  TooltipComponent,
  LegendComponent,
  MarkPointComponent,
  MarkLineComponent,
  AriaComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

// R21 + R57：按需注册（极值点与无障碍 ARIA 描述组件，仍仅在 Chart.jsx 内按需加载）
echarts.use([
  LineChart,
  RadarChart,
  BarChart,
  ScatterChart,
  PieChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  MarkPointComponent,
  MarkLineComponent,
  AriaComponent,
  CanvasRenderer,
])

import { enrichChart, deriveChartMeta, chartOption } from './charts/optionBuilders'

function KpiValue({ val }) {
  const s = String(val ?? '')
  const [shown, setShown] = useState(s)
  useEffect(() => {
    const m = /^([+-]?)(\d+(?:\.\d+)?)(.*)$/.exec(s.trim())
    if (!m || typeof window === 'undefined' ||
        window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
      setShown(s)
      return undefined
    }
    const sign = m[1]
    const target = Number(m[2])
    const suffix = m[3]
    if (!Number.isFinite(target) || suffix.includes('/')) {
      setShown(s)
      return undefined
    }
    const isInt = !m[2].includes('.')
    const dur = 420
    const t0 = performance.now()
    let raf = 0
    const step = (now) => {
      const p = Math.min(1, (now - t0) / dur)
      const eased = 1 - Math.pow(1 - p, 3)
      const cur = target * eased
      const numStr = isInt ? String(Math.round(cur)) : (Math.round(cur * 10) / 10).toFixed(1)
      setShown(`${sign}${numStr}${suffix}`)
      if (p < 1) raf = requestAnimationFrame(step)
      else setShown(s)
    }
    raf = requestAnimationFrame(step)
    return () => cancelAnimationFrame(raf)
  }, [s])
  return <strong className="ky-kpi-val">{shown}</strong>
}

function _evalUserScore(score, target) {
  const s = Number(score)
  if (!Number.isFinite(s) || !target) return null
  const q10 = Number(target.q10)
  const q25 = Number.isFinite(Number(target.q25)) ? Number(target.q25) : Number(target.q50) - 0.5263 * (Number(target.q50) - q10)
  const q50 = Number(target.q50)
  const q75 = Number.isFinite(Number(target.q75)) ? Number(target.q75) : Number(target.q50) + 0.5263 * (Number(target.q90) - Number(target.q50))
  const q90 = Number(target.q90)
  const diff = Math.round((s - q50) * 10) / 10
  const sign = diff > 0 ? `+${diff}` : `${diff}`
  if (s < q10) return { label: `低于 80% 下沿 (${sign} 分)`, tone: 'low' }
  if (s < q25) return { label: `处于冲刺下带 (${sign} 分)`, tone: 'tight' }
  if (s < q50) return { label: `50% 核心带偏下 (${sign} 分)`, tone: 'mid' }
  if (s < q75) return { label: `50% 核心带偏上 (${sign} 分)`, tone: 'good' }
  if (s < q90) return { label: `高于核心带 (${sign} 分)`, tone: 'safe' }
  return { label: `高于 80% 上沿 (${sign} 分)`, tone: 'safe' }
}

function ChartCard({ chart, citations, dark = false, msgId = null, onFollowup = null }) {
  const [view, setView] = useState('chart')
  const [expanded, setExpanded] = useState(false)
  const [estScore, setEstScore] = useState(() => (
    chart?.type === 'forecast_band' && chart?.target?.user_score != null
      ? Number(chart.target.user_score)
      : null
  ))
  const stageId = useId()
  // R57b（A7）：先按同消息 citations 补 natline/W，再结合实时估分做标题/KPI/option 派生。
  const enrichedBase = useMemo(() => enrichChart(chart, citations), [chart, citations])
  const enriched = useMemo(() => {
    if (enrichedBase?.type !== 'forecast_band' || !Number.isFinite(estScore)) return enrichedBase
    return {
      ...enrichedBase,
      target: {
        ...enrichedBase.target,
        user_score: Math.round(estScore * 10) / 10,
      },
    }
  }, [enrichedBase, estScore])
  const meta = useMemo(() => deriveChartMeta(enriched), [enriched])
  // R51 + R57：option 在图表 payload 或 dark 主题变化时重建（原来每次父级 token 渲染都新建对象，
  // echarts-for-react 会跟着重发 setOption；审计 D4-F8；勾点②依赖必须含 dark）。
  const opt = useMemo(() => chartOption(enriched, dark), [enriched, dark])
  const scoreRange = useMemo(() => {
    if (enrichedBase?.type !== 'forecast_band') return null
    const t = enrichedBase.target
    if (!t || !Number.isFinite(Number(t.q10)) || !Number.isFinite(Number(t.q90))) return null
    const nat = Number.isFinite(Number(t.nat_line)) ? Number(t.nat_line) : Number(t.q10) - 25
    const lo = Math.max(0, Math.floor(Math.min(Number(t.q10) - 25, nat) / 5) * 5)
    const hi = Math.ceil(Math.max(Number(t.q90) + 25, Number(t.q50) + 40) / 5) * 5
    return { min: lo, max: Math.max(lo + 50, hi), mid: Math.round(Number(t.q50)) }
  }, [enrichedBase])
  const scoreEval = useMemo(
    () => (enrichedBase?.type === 'forecast_band' && Number.isFinite(estScore) ? _evalUserScore(estScore, enrichedBase.target) : null),
    [enrichedBase, estScore],
  )
  const anomalyDriver = useMemo(() => {
    if (enrichedBase?.type !== 'forecast_band') return null
    const drvs = enrichedBase.target?.shock_drivers
    if (!Array.isArray(drvs)) return null
    return drvs.find((d) => /口径|疑似/.test(String(d || ''))) || null
  }, [enrichedBase])
  const wrapRef = useRef(null)
  const chartRef = useRef(null)
  const fsWrapRef = useRef(null)
  const fsChartRef = useRef(null)
  // R47c：ECharts 在切会话重挂载时可能赶在布局前 init，留下空容器（canvas=0）。
  // 等两帧让卡片拿到实际宽高再挂载实例；数据仍在 chart payload，不影响持久化。
  const [ready, setReady] = useState(false)
  useEffect(() => {
    // 不用 rAF：IAB/后台标签会节流，切会话时可能永远不触发，图表会只剩标题。
    const timer = setTimeout(() => setReady(true), 0)
    return () => clearTimeout(timer)
  }, [])
  // R32：echarts 只在首次渲染定宽，之后不跟随视口——手机旋转、切标签、视口变化都会留下
  // 按旧宽度画的 canvas（实测 687px 画进 344px 卡片、右侧数据被裁）。监听**容器**尺寸
  // （比 window.resize 更准，抽屉开合等内部变化也能捕获），去抖 120ms 后 resize()。
  useEffect(() => {
    const el = wrapRef.current
    if (!el || typeof ResizeObserver === 'undefined') return undefined
    let timer = 0
    const ro = new ResizeObserver(() => {
      clearTimeout(timer)
      timer = setTimeout(() => {
        const inst = chartRef.current && chartRef.current.getEchartsInstance
          ? chartRef.current.getEchartsInstance() : null
        if (inst) inst.resize()
      }, 120)
    })
    ro.observe(el)
    return () => { clearTimeout(timer); ro.disconnect() }
  }, [])

  // 全屏放大态 ResizeObserver + Esc 关闭
  useEffect(() => {
    if (!expanded) return undefined
    const onKey = (e) => { if (e.key === 'Escape') setExpanded(false) }
    window.addEventListener('keydown', onKey)
    const el = fsWrapRef.current
    let timer = 0
    let ro = null
    if (el && typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(() => {
        clearTimeout(timer)
        timer = setTimeout(() => {
          const inst = fsChartRef.current?.getEchartsInstance?.()
          if (inst) inst.resize()
        }, 100)
      })
      ro.observe(el)
    }
    return () => {
      window.removeEventListener('keydown', onKey)
      clearTimeout(timer)
      ro?.disconnect()
    }
  }, [expanded])

  // 确保 canvas 节点自身与容器均具备非空 aria-label（满足 WCAG 2.1 AA 与 DOM 探针断言）
  useEffect(() => {
    if (!ready || view !== 'chart' || !meta?.ariaSummary) return
    const cv = wrapRef.current?.querySelector('canvas')
    if (cv) cv.setAttribute('aria-label', meta.ariaSummary)
  }, [ready, view, meta, opt])

  const exportPng = () => {
    const inst = (expanded ? fsChartRef.current : chartRef.current)?.getEchartsInstance?.()
    if (!inst) return
    try {
      const url = inst.getDataURL({
        type: 'png',
        pixelRatio: 2,
        backgroundColor: dark ? '#1A1A19' : '#FFFFFF',
      })
      const a = document.createElement('a')
      a.href = url
      a.download = `${(meta?.heading || 'kaoyan-chart').replace(/[\\/:*?"<>|\s]+/g, '_')}.png`
      a.click()
    } catch { /* 静默 */ }
  }

  const onEvents = useMemo(
    () => ({
      click: (p) => {
        if (chart?.type !== 'line' && chart?.type !== 'bar' && chart?.type !== 'forecast_band') return
        const y = Number(String(p?.name || '').replace(/[^\d]/g, ''))
        if (typeof window !== 'undefined' && Number.isFinite(y) && y >= 2015 && y <= 2035) {
          window.dispatchEvent(
            new CustomEvent('ky:cite-focus', {
              detail: { year: y, seriesName: p?.seriesName, msgId },
            })
          )
        }
      },
    }),
    [msgId, chart?.type]
  )

  if (!opt || !meta) return null

  return (
    <section className="ky-chart" role="region" aria-label={meta.heading} ref={wrapRef}>
      <header className="ky-chart-head">
        <div className="ky-chart-titles">
          <div className="ky-chart-title-row">
            <h4 className="ky-chart-heading">{meta.heading}</h4>
            <span className="ky-chart-badge" data-source={meta.badgeSource}>
              {meta.badgeLabel}
            </span>
          </div>
          <p className="ky-chart-sub">{meta.sub}</p>
        </div>
        <div className="ky-chart-head-right">
          <div className="ky-chart-actions" role="tablist" aria-label="视图切换">
            <button
              type="button"
              role="tab"
              aria-selected={view === 'chart'}
              aria-controls={stageId}
              className={`ky-chart-tab ky-ripple-host ${view === 'chart' ? 'on' : ''}`}
              onClick={(e) => { triggerRipple(e); setView('chart') }}
            >
              <BarChart3 size={13} className="ky-ic" aria-hidden="true" />
              <span>图表</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={view === 'table'}
              aria-controls={stageId}
              className={`ky-chart-tab ky-ripple-host ${view === 'table' ? 'on' : ''}`}
              onClick={(e) => { triggerRipple(e); setView('table') }}
            >
              <Table2 size={13} className="ky-ic" aria-hidden="true" />
              <span>数据表</span>
            </button>
          </div>
          {view === 'chart' && (
            <div className="ky-chart-tools">
              <button type="button" className="ky-chart-toolbtn" title="导出高清 PNG" aria-label="导出高清 PNG" onClick={exportPng}>
                <Download size={14} className="ky-ic" />
              </button>
              <button type="button" className="ky-chart-toolbtn" title="放大对比" aria-label="放大对比" onClick={() => setExpanded(true)}>
                <Maximize2 size={14} className="ky-ic" />
              </button>
            </div>
          )}
        </div>
      </header>

      <div className="ky-chart-kpis">
        {meta.kpis.map((k, idx) => (
          <div key={idx} className={`ky-kpi-chip${k.tone === 'core' ? ' is-core' : ''}`}>
            <span className="ky-kpi-label">{k.label}</span>
            <div className="ky-kpi-row">
              <KpiValue val={k.val} />
              {k.delta && (
                <span className="ky-kpi-delta" data-trend={k.trend || 'flat'}>
                  {k.delta}
                </span>
              )}
            </div>
            {Number.isFinite(k.pct) && (
              <div className="ky-kpi-bar" aria-hidden="true">
                <div
                  className={`ky-kpi-bar-fill is-${k.tone || 'warm'}`}
                  style={{ width: `${Math.max(2, Math.min(100, k.pct))}%` }}
                />
              </div>
            )}
          </div>
        ))}
      </div>

      {enrichedBase?.type === 'forecast_band' && scoreRange && (
        <div className="ky-fc-sim" data-testid="forecast-score-sim">
          <span className="ky-fc-sim-label">估分定位</span>
          <input
            type="range"
            className="ky-fc-sim-range"
            min={scoreRange.min}
            max={scoreRange.max}
            step={1}
            value={Number.isFinite(estScore) ? estScore : scoreRange.mid}
            aria-label="预估总分滑块"
            onChange={(e) => setEstScore(Number(e.target.value))}
          />
          <input
            type="number"
            className="ky-fc-sim-num"
            min={scoreRange.min}
            max={scoreRange.max}
            placeholder={`${scoreRange.mid}`}
            value={Number.isFinite(estScore) ? estScore : ''}
            aria-label="输入预估总分"
            onChange={(e) => {
              const raw = e.target.value.trim()
              if (!raw) { setEstScore(null); return }
              const v = Number(raw)
              if (Number.isFinite(v)) setEstScore(Math.max(0, Math.min(500, v)))
            }}
          />
          {scoreEval ? (
            <span className={`ky-fc-sim-pill is-${scoreEval.tone}`}>{scoreEval.label}</span>
          ) : (
            <span className="ky-fc-sim-hint">拖动或输入分数实时叠加到图上</span>
          )}
          {Number.isFinite(estScore) && (
            <button type="button" className="ky-fc-sim-clear" onClick={() => setEstScore(null)}>清除</button>
          )}
        </div>
      )}

      {anomalyDriver && (
        <div className="ky-fc-anomaly" role="status">
          <span className="ky-fc-anomaly-txt">{anomalyDriver}</span>
          {onFollowup && enrichedBase?.school && (
            <button
              type="button"
              className="ky-fc-anomaly-btn"
              onClick={() => onFollowup(`核实 ${enrichedBase.school} ${enrichedBase.major_code || ''} 2026与2027招生计划及推免口径差异`.trim())}
            >
              一键核实口径
            </button>
          )}
        </div>
      )}

      <div
        className="ky-chart-stage"
        id={stageId}
        role={view === 'chart' ? 'img' : undefined}
        aria-label={view === 'chart' ? meta.ariaSummary : undefined}
      >
        {view === 'chart' ? (
          ready && (
            <EChartsBox
              ref={chartRef}
              echarts={echarts}
              theme={dark ? 'ky-dark' : 'ky-light'}
              option={opt}
              notMerge
              onEvents={onEvents}
              onChartReady={(inst) => {
                const cv = inst?.getDom?.()?.querySelector?.('canvas')
                if (cv && meta.ariaSummary) cv.setAttribute('aria-label', meta.ariaSummary)
              }}
              style={{ width: '100%', height: meta.preferredHeight || 260 }}
              opts={{ renderer: 'canvas', backgroundColor: 'transparent' }}
            />
          )
        ) : (
          <div className="ky-chart-table-wrap">
            <table className="ky-chart-table" aria-label={`${meta.heading} 数据表`}>
              <thead>
                <tr>
                  {meta.tableHeaders.map((th) => (
                    <th key={th.key} scope="col" data-num={th.num ? 'true' : undefined}>
                      {th.label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {meta.tableRows.map((row, ri) => (
                  <tr key={ri}>
                    <td>{row.label ?? row.year}</td>
                    {row.cells.map((cell, ci) => (
                      <td
                        key={ci}
                        data-num={cell.num ? 'true' : undefined}
                        data-trend={cell.trend && cell.trend !== 'flat' ? cell.trend : undefined}
                      >
                        {cell.text}
                        {cell.derived && <span className="ky-chart-derived-tag">[校线]</span>}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <footer className="ky-chart-foot">
        <span>{meta.footLeft}</span>
        <span>{meta.footRight}</span>
      </footer>

      {expanded && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={`${meta.heading} 大图视图`}
          style={{
            position: 'fixed', inset: 0, zIndex: 1200,
            background: 'rgba(15, 23, 42, 0.56)',
            backdropFilter: 'blur(4px)',
            display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 16,
          }}
          onClick={() => setExpanded(false)}
        >
          <div
            ref={fsWrapRef}
            className="ky-chart"
            style={{ width: 'min(1040px, 96vw)', maxHeight: '90vh', margin: 0, boxShadow: 'var(--ky-shadow-float)' }}
            onClick={(e) => e.stopPropagation()}
          >
            <header className="ky-chart-head">
              <div className="ky-chart-titles">
                <div className="ky-chart-title-row">
                  <h4 className="ky-chart-heading">{meta.heading}</h4>
                  <span className="ky-chart-badge" data-source={meta.badgeSource}>{meta.badgeLabel}</span>
                </div>
                <p className="ky-chart-sub">{meta.sub}</p>
              </div>
              <div className="ky-chart-tools">
                <button type="button" className="ky-chart-toolbtn" title="导出高清 PNG" aria-label="导出高清 PNG" onClick={exportPng}>
                  <Download size={14} className="ky-ic" />
                </button>
                <button type="button" className="ky-chart-toolbtn" title="关闭大图" aria-label="关闭大图" onClick={() => setExpanded(false)}>
                  <X size={15} className="ky-ic" />
                </button>
              </div>
            </header>
            <EChartsBox
              ref={fsChartRef}
              echarts={echarts}
              theme={dark ? 'ky-dark' : 'ky-light'}
              option={opt}
              notMerge
              onEvents={onEvents}
              onChartReady={(inst) => {
                const cv = inst?.getDom?.()?.querySelector?.('canvas')
                if (cv && meta.ariaSummary) cv.setAttribute('aria-label', meta.ariaSummary)
              }}
              style={{ width: '100%', height: 'min(520px, 64vh)' }}
              opts={{ renderer: 'canvas', backgroundColor: 'transparent' }}
            />
          </div>
        </div>
      )}
    </section>
  )
}

// R51：chart payload 未变时跳过重渲染（父级 token 流仍会频繁 setState）
export default memo(ChartCard)
export { deriveChartMeta, chartOption }
