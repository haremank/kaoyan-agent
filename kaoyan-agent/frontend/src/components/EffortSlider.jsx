// 思考强度 3 档弹性渐变滑块（low / med / high），极简纯滑轨 + 实体磁吸动效
import React, { useRef, useState } from 'react'

const LEVELS = ['low', 'med', 'high']

function clamp(v, lo, hi) {
  return Math.min(hi, Math.max(lo, v))
}

export default function EffortSlider({ value = 'low', onChange, compact = false }) {
  const cur = LEVELS.includes(value) ? value : 'low'
  const idx = LEVELS.indexOf(cur)
  const snapP = idx / (LEVELS.length - 1)

  const wrapRef = useRef(null)
  const [dragging, setDragging] = useState(false)
  const [dragP, setDragP] = useState(null)

  const displayP = dragging && dragP !== null ? dragP : snapP
  const previewIdx = clamp(Math.round(displayP * (LEVELS.length - 1)), 0, LEVELS.length - 1)
  const displayLevel = LEVELS[previewIdx]

  const commitIdx = (nextIdx) => {
    const next = LEVELS[clamp(nextIdx, 0, LEVELS.length - 1)]
    if (onChange && next !== cur) onChange(next)
  }

  const ratioFromEvent = (e) => {
    const rect = wrapRef.current?.getBoundingClientRect()
    if (!rect || rect.width <= 0) return snapP
    const pad = 11
    const span = Math.max(1, rect.width - pad * 2)
    return clamp((e.clientX - rect.left - pad) / span, 0, 1)
  }

  const onPointerDown = (e) => {
    if (e.button !== 0 && e.pointerType === 'mouse') return
    e.currentTarget.setPointerCapture?.(e.pointerId)
    setDragging(true)
    setDragP(ratioFromEvent(e))
  }

  const onPointerMove = (e) => {
    if (!dragging) return
    setDragP(ratioFromEvent(e))
  }

  const finishDrag = (e) => {
    if (!dragging) return
    const r = e ? ratioFromEvent(e) : (dragP ?? snapP)
    const snapped = clamp(Math.round(r * (LEVELS.length - 1)), 0, LEVELS.length - 1)
    setDragging(false)
    setDragP(null)
    commitIdx(snapped)
  }

  return (
    <div
      className={`ky-effort-slider ${compact ? 'is-compact' : ''}`}
      data-testid="effort-slider"
      data-level={displayLevel}
      data-dragging={dragging ? 'true' : undefined}
      style={{ '--ky-effort-p': displayP }}
    >
      <div className="ky-effort-head">
        <span className="ky-effort-lbl">思考强度</span>
        <strong key={displayLevel} className="ky-effort-val" data-level={displayLevel}>
          {displayLevel}
        </strong>
      </div>
      <div
        ref={wrapRef}
        className="ky-effort-track-wrap"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={finishDrag}
        onPointerCancel={finishDrag}
      >
        <div className="ky-effort-track" aria-hidden="true">
          <span className="ky-effort-ticks">
            <span className={`ky-effort-tick ${previewIdx >= 0 ? 'is-lit' : ''}`} style={{ '--t': 0 }} />
            <span className={`ky-effort-tick ${previewIdx >= 1 ? 'is-lit' : ''}`} style={{ '--t': 0.5 }} />
            <span className={`ky-effort-tick ${previewIdx >= 2 ? 'is-lit' : ''}`} style={{ '--t': 1 }} />
          </span>
        </div>
        <input
          type="range"
          min={0}
          max={2}
          step={1}
          value={idx}
          aria-label="思考强度"
          aria-valuetext={cur}
          className="ky-effort-range"
          onChange={(e) => commitIdx(Number(e.target.value))}
        />
        <span className="ky-effort-thumb" aria-hidden="true" />
      </div>
    </div>
  )
}
