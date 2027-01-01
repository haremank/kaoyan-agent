// R50 + R52 + V3: 思考链时间线（CSS Grid 平滑折叠 + 呼吸脉冲指示 + 矢量图标）
import React, { useEffect, useRef, useState } from 'react'
import { ChevronRight, CheckCircle2 } from 'lucide-react'

function ThinkingTimeline({ steps, thinking, live, elapsedMs }) {
  const [open, setOpen] = useState(!!live)
  const [tick, setTick] = useState(0)
  const bodyRef = useRef(null)
  useEffect(() => { setOpen(!!live) }, [live])
  useEffect(() => {
    if (!live) return undefined
    const t = setInterval(() => setTick(x => x + 1), 1000)
    return () => clearInterval(t)
  }, [live])
  useEffect(() => {
    const el = bodyRef.current
    if (open && el) el.scrollTop = el.scrollHeight
  }, [open, steps, thinking])
  if (!steps.length && !thinking) return null
  const secs = elapsedMs ? (elapsedMs / 1000).toFixed(1) + 's' : ''
  return (
    <div className={`ky-think ${live ? 'ky-think-live' : ''} ${open ? 'is-open' : ''}`}>
      <button type="button" className="ky-think-toggle" onClick={() => setOpen(!open)}
              aria-expanded={open}>
        <span className={`ky-think-caret ${open ? 'is-open' : ''}`} aria-hidden="true">
          <ChevronRight size={14} className="ky-ic" />
        </span>
        {live
          ? (
            <span className="ky-think-now">
              <span className="ky-think-pulse" aria-hidden="true" />
              <span>思考中…（{steps.length} 步{tick ? ' · ' + tick + 's' : ''}）</span>
            </span>
          )
          : (
            <span className="ky-think-now">
              <CheckCircle2 size={13} className="ky-ic" aria-hidden="true" />
              <span>思考过程（{steps.length} 步{secs ? ' · ' + secs : ''}{thinking ? ' · 含模型推理' : ''}）</span>
            </span>
          )}
      </button>
      <div className={`ky-think-collapse ${open ? 'is-open' : ''}`} aria-hidden={!open}>
        <div className="ky-think-body" ref={bodyRef}>
          {steps.map((s, i) => (
            <div key={i}
                 className={`ky-step ${live && i === steps.length - 1 ? 'ky-step-live' : ''}`}>
              <span className="ky-step-label">{s.label}</span>
              {s.detail && <span className="ky-step-detail">{typeof s.detail === 'string' ? s.detail : JSON.stringify(s.detail)}</span>}
            </div>
          ))}
          {thinking && <div className="ky-reasoning">{thinking}</div>}
        </div>
      </div>
    </div>
  )
}

export default React.memo(ThinkingTimeline)
