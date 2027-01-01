// KAOYAN-ARCH-OPT-20261228-01 (F-07 hardened): 白名单 ui_widget 注册表 + ErrorBoundary。
// 安全约束：拒绝数组 props、剔除危险保留键，任一组件抛错时仅局部降级不崩 ChatPage。
import React from 'react'

const ALLOWED_WIDGETS = new Set([
  'score_simulator',
  'compare_matrix',
  'boom_bust_radar',
  'subject_change_timeline',
  'adjust_radar',
  'exam_calendar',
  'school_brief_card',
  'forecast_band_badge',
])

const FORBIDDEN_KEYS = new Set([
  'dangerouslySetInnerHTML',
  '__proto__',
  'constructor',
  'prototype',
  'ref',
  'key',
  'children',
])

class WidgetErrorBoundary extends React.Component {
  constructor(props) {
    super(props)
    this.state = { hasError: false }
  }

  static getDerivedStateFromError() {
    return { hasError: true }
  }

  render() {
    if (this.state.hasError) {
      return <div className="ky-ui-widget-fallback">组件渲染失败，已自动降级为纯文本引用。</div>
    }
    return this.props.children
  }
}

export function sanitizeWidgetProps(raw) {
  if (raw == null || typeof raw !== 'object' || Array.isArray(raw)) return null
  const clean = {}
  for (const [k, v] of Object.entries(raw)) {
    if (FORBIDDEN_KEYS.has(k)) continue
    clean[k] = v
  }
  return clean
}

export function isValidUiWidgetEvent(event) {
  if (!event || event.type !== 'ui_widget' || !event.data) return false
  const { widget, source, props } = event.data
  return (
    source === 'deterministic_tool' &&
    typeof widget === 'string' &&
    ALLOWED_WIDGETS.has(widget) &&
    sanitizeWidgetProps(props) !== null
  )
}

export default function WidgetRegistry({ event, registry = {} }) {
  if (!isValidUiWidgetEvent(event)) return null
  const { widget, props, title } = event.data
  const safeProps = sanitizeWidgetProps(props)
  const Comp = Object.prototype.hasOwnProperty.call(registry, widget) ? registry[widget] : null
  if (!Comp || !safeProps) return null
  return (
    <WidgetErrorBoundary key={`${widget}:${event.seq ?? ''}`}>
      <div className="ky-ui-widget" data-widget-type={widget}>
        {title ? <div className="ky-ui-widget-title">{title}</div> : null}
        <Comp {...safeProps} />
      </div>
    </WidgetErrorBoundary>
  )
}
