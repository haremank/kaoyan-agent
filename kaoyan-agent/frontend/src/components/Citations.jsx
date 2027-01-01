// R50/R57/R52: 引用 pill + 来源面板（矢量图标 + 波纹触感 + 双向联动）。
import React, { useEffect, useRef, useState } from 'react'
import { Drawer, Tag } from 'antd'
import { Link2, X, ExternalLink, FileSearch } from 'lucide-react'
import { _safeUrl } from '../lib/client'
import { triggerRipple } from '../lib/ripple'

const FIELD_LABELS = new Map([
  ['retest_score', ['复试线', '分']],
  ['exam_quota', ['统考计划', '人']],
  ['plan_quota', ['计划名额', '人']],
  ['total_plan_quota', ['总计划名额', '人']],
])

function _siteOf(c) {
  try { return new URL(c.url).hostname.replace(/^www\./, '') } catch { return '来源' }
}

function _renderHighlightedParent(parentText, child, span = null) {
  const pt = String(parentText || '')
  if (span && span.kind !== 'db_row') {
    const start = Number.isInteger(span.utf16_start) ? span.utf16_start : span.char_start
    const end = Number.isInteger(span.utf16_end) ? span.utf16_end : span.char_end
    if (
      Number.isInteger(start) &&
      Number.isInteger(end) &&
      start >= 0 &&
      end > start &&
      end <= pt.length
    ) {
      return (
        <>
          {pt.slice(0, start)}
          <mark className="ky-cite-mark" data-match-mode={span.match_mode || 'span'}>
            {pt.slice(start, end)}
          </mark>
          {pt.slice(end)}
        </>
      )
    }
  }
  const ch = String(child || '').trim()
  if (!ch || ch.length < 6) return pt
  const probes = [ch.slice(0, 24)]
  const mid = Math.max(0, Math.floor(ch.length / 2) - 12)
  if (ch.length > 36) probes.push(ch.slice(mid, mid + 24))
  const parts = ch.split(/[。；;\n]+/).map((s) => s.trim()).filter((s) => s.length >= 8)
  if (parts.length > 0) probes.push(parts[0].slice(0, 24))
  let pos = -1
  let hitLen = 0
  for (const probe of probes) {
    if (!probe || probe.length < 6) continue
    const idx = pt.indexOf(probe)
    if (idx >= 0) {
      pos = idx
      hitLen = probe.length
      break
    }
  }
  if (pos < 0) return pt
  return (
    <>
      {pt.slice(0, pos)}
      <mark className="ky-cite-mark">{pt.slice(pos, pos + hitLen)}</mark>
      {pt.slice(pos + hitLen)}
    </>
  )
}

function Citations({ citations, msgId = null, corrected = false, defaultOpen = false }) {
  const [open, setOpen] = useState(Boolean(defaultOpen))
  const [expandedIdx, setExpandedIdx] = useState({})
  const [inspectItem, setInspectItem] = useState(null)
  const citesRef = useRef(citations)
  citesRef.current = citations
  const panelRef = useRef(null)

  useEffect(() => {
    if (!open) return
    const onKey = (e) => { if (e.key === 'Escape') setOpen(false) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open])

  useEffect(() => {
    let timer = null
    const onFocus = (e) => {
      const list = citesRef.current
      if (!list || !list.length) return
      const d = e.detail || {}
      if ((d.msgId != null || msgId != null) &&
          String(d.msgId ?? '') !== String(msgId ?? '')) return
      let idx = typeof d.index === 'number' && Number.isFinite(d.index) ? d.index : -1
      if ((idx < 0 || idx >= list.length) && d.year != null) {
        idx = list.findIndex(c => Number(c.year) === Number(d.year))
      }
      if (idx < 0 || idx >= list.length) return
      setOpen(true)
      const focusItem = () => {
        const root = panelRef.current || document
        const el = root.querySelector(`[data-src-idx="${idx}"]`)
        if (!el) return false
        el.scrollIntoView({ behavior: 'smooth', block: 'center' })
        el.classList.remove('ky-srcitem-flash')
        void el.offsetWidth
        el.classList.add('ky-srcitem-flash')
        if (timer) clearTimeout(timer)
        timer = setTimeout(() => { el.classList.remove('ky-srcitem-flash') }, 1500)
        return true
      }
      requestAnimationFrame(() => {
        if (!focusItem()) {
          requestAnimationFrame(() => { focusItem() })
        }
      })
    }
    window.addEventListener('ky:cite-focus', onFocus)
    return () => {
      window.removeEventListener('ky:cite-focus', onFocus)
      if (timer) clearTimeout(timer)
    }
  }, [msgId])

  const shown = (citations || [])
    .map((c, i) => ({ c, i, url: _safeUrl(c?.url) }))
    .filter((x) => !!(x.url || x.c?.evidence_ref || x.c?.quote))
  if (!citations || !citations.length || !shown.length) return null
  const nShown = shown.length
  const _cragColor = (tag) => {
    const s = String(tag || '')
    if (s.startsWith('CRAG:high') || s.startsWith('CRAG:CORRECT')) return 'green'
    if (s.startsWith('CRAG:medium') || s.startsWith('CRAG:AMBIGUOUS')) return 'gold'
    if (s.startsWith('CRAG:low') || s.startsWith('CRAG:INCORRECT')) return 'red'
    return 'blue'
  }
  return (
    <>
      <button
        type="button"
        className="ky-cite-pill ky-ripple-host"
        onClick={(e) => {
          triggerRipple(e)
          setOpen(!open)
        }}
      >
        <span className="ky-cite-pill-ic" aria-hidden="true">
          <Link2 size={13} className="ky-ic" />
        </span>
        {`${nShown} 个来源`}
        {/* O1：数字经确定性校正时，在引用 pill 旁显式标注（不静默） */}
        {corrected && <span className="ky-cite-corrected" title="部分数字未通过库内证据溯源校验，已按确定性规则移除">已校正</span>}
      </button>
      {open && (
        <div className="ky-srcpanel" ref={panelRef}>
          <div className="ky-srcpanel-head">
            <span>来源 · {nShown}</span>
            <button type="button" aria-label="关闭来源面板" onClick={() => setOpen(false)}>
              <X size={15} className="ky-ic" />
            </button>
          </div>
          {shown.map(({ c, i, url }) => {
            const metaTags = [
              c.grade,
              c.line_grain,
              c.caliber,
              c.value_status,
              c.year ? `${c.year}年` : null,
              c.crag_grade ? `CRAG:${c.crag_grade}` : null,
              c.checked_at ? `核验:${String(c.checked_at).slice(0, 10)}` : null,
            ].filter(Boolean)
            const hasParent = !!(c.parent_text && c.parent_text.length > 0)
            const isExp = !!expandedIdx[i]
            const body = (
              <>
                <span className="ky-srcitem-num">{i + 1}</span>
                <span className="ky-srcitem-body">
                  <span className="ky-srcitem-title">
                    {(c.quote || c.evidence_ref || '').slice(0, 50)}
                  </span>
                  <span className="ky-srcitem-site">
                    {url ? (
                      <>{_siteOf(c)} <ExternalLink size={10} className="ky-ic" aria-hidden="true" /></>
                    ) : '库内结构化官方记录'}
                  </span>
                  {metaTags.length > 0 && (
                    <span className="ky-srcitem-ptr">{metaTags.join(' · ')}</span>
                  )}
                </span>
              </>
            )
            return (
              <div key={i} data-src-idx={i}>
                {url ? (
                  <a className="ky-srcitem" href={url} target="_blank" rel="noreferrer">{body}</a>
                ) : (
                  <div
                    className="ky-srcitem"
                    role="button"
                    tabIndex={0}
                    onClick={() => setInspectItem({ c, i, url: null, metaTags })}
                    onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') setInspectItem({ c, i, url: null, metaTags }) }}
                    style={{ cursor: 'pointer' }}
                  >
                    {body}
                  </div>
                )}
                {Array.isArray(c.fields) && c.fields.slice(0, 8).map((f, fieldIndex) => {
                  const parts = f && FIELD_LABELS.get(f.key)
                  if (!parts || !Number.isInteger(f.value) || f.value < 0) return null
                  const [label, unit] = parts
                  const context = [c.school, c.year ? `${c.year}年` : '', c.major_code,
                    f.department, f.scope, f.direction]
                    .filter(v => typeof v === 'string' && v).join(' · ')
                  return url ? (
                    <a className="ky-srcitem" key={fieldIndex} href={url} target="_blank" rel="noreferrer">
                      <span className="ky-srcitem-body">
                        <span className="ky-srcitem-title">{`${label} ${f.value} ${unit}`}</span>
                        <span className="ky-srcitem-ptr">{context}</span>
                      </span>
                    </a>
                  ) : (
                    <div className="ky-srcitem" key={fieldIndex}>
                      <span className="ky-srcitem-body">
                        <span className="ky-srcitem-title">{`${label} ${f.value} ${unit}`}</span>
                        <span className="ky-srcitem-ptr">{context}</span>
                      </span>
                    </div>
                  )
                })}
                <div style={{ paddingLeft: 28, marginBottom: 6, display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                  {hasParent && (
                    <button
                      type="button"
                      className="ky-suggest-chip"
                      style={{ fontSize: 11, padding: '2px 8px' }}
                      onClick={() => setExpandedIdx(prev => ({ ...prev, [i]: !prev[i] }))}
                    >
                      {isExp ? '收起完整原文段' : '查看完整原文段'}
                    </button>
                  )}
                  <button
                    type="button"
                    className="ky-suggest-chip"
                    style={{ fontSize: 11, padding: '2px 8px', display: 'inline-flex', alignItems: 'center', gap: 4 }}
                    onClick={() => setInspectItem({ c, i, url, metaTags })}
                  >
                    <FileSearch size={11} className="ky-ic" /> 溯源抽屉
                  </button>
                </div>
                {hasParent && isExp && (
                  <div style={{ paddingLeft: 28, marginBottom: 6 }}>
                    <pre className="ky-cite-parent-pre">
                      {_renderHighlightedParent(c.parent_text, c.matched_child || c.quote, c.span)}
                    </pre>
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
      <Drawer
        open={Boolean(inspectItem)}
        onClose={() => setInspectItem(null)}
        width="min(480px, 100vw)"
        title={inspectItem ? `来源 [${inspectItem.i + 1}] 溯源检视` : '来源溯源'}
      >
        {inspectItem ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10, fontSize: 13 }}>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
              {(inspectItem.metaTags || []).map((t, k) => (
                <Tag key={k} color={_cragColor(t)}>{t}</Tag>
              ))}
              {inspectItem.c.school ? <Tag color="geekblue">{inspectItem.c.school}</Tag> : null}
              {inspectItem.c.major_code ? <Tag>{inspectItem.c.major_code}</Tag> : null}
              {inspectItem.c.span && inspectItem.c.span.kind === 'db_row' && inspectItem.c.span.row_id != null ? (
                <Tag color="cyan" data-span-kind="db_row">行 #{inspectItem.c.span.row_id}</Tag>
              ) : null}
            </div>
            {inspectItem.url ? (
              <div>
                <a href={inspectItem.url} target="_blank" rel="noreferrer" style={{ wordBreak: 'break-all' }}>
                  {inspectItem.url} <ExternalLink size={12} className="ky-ic" />
                </a>
              </div>
            ) : (
              <div style={{ fontSize: 12, color: 'var(--ky-text-muted)' }}>
                来源类型：库内已核验结构化记录（无独立外链）
              </div>
            )}
            {inspectItem.c.quote ? (
              <div style={{ background: 'var(--ky-surface-2, var(--ky-bg-subtle))', border: '1px solid var(--ky-border)', borderRadius: 6, padding: 10 }}>
                <div style={{ fontSize: 11.5, color: 'var(--ky-text-muted)', marginBottom: 4 }}>命中文摘</div>
                <div style={{ whiteSpace: 'pre-wrap' }}>{inspectItem.c.quote}</div>
              </div>
            ) : null}
            {inspectItem.c.parent_text ? (
              <div>
                <div style={{ fontSize: 11.5, color: 'var(--ky-text-muted)', marginBottom: 4 }}>所属完整父块 / 原表</div>
                <pre className="ky-cite-parent-pre" style={{ maxHeight: 380, overflow: 'auto' }}>
                  {_renderHighlightedParent(inspectItem.c.parent_text, inspectItem.c.matched_child || inspectItem.c.quote, inspectItem.c.span)}
                </pre>
              </div>
            ) : null}
          </div>
        ) : null}
      </Drawer>
    </>
  )
}

export default React.memo(Citations)
