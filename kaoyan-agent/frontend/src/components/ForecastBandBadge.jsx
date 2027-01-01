// R2-F.1b：预测区间徽章。独立成文件，避免 SchoolBriefCard/CompareMatrix 为取这个只用 Tag
// 的小组件而把整个 ScoreSimulator chunk（含 rc-slider）静态拖进首屏 ChatPage 依赖。
import React from 'react'
import { Tag } from 'antd'

const SIGNAL_COLOR = {
  '涨分高风险': 'red',
  '剧烈波动预警': 'orange',
  '潜在爆冷机会': 'cyan',
  '高位击穿下沿（观察捡漏）': 'cyan',
  '高位回调（回归均值）': 'blue',
  '新建参考（低分观察·禁保）': 'geekblue',
  '热门新设（双尾高波动·禁保）': 'purple',
  '历年走势平稳': 'green',
  '数据不足暂不出具区间': 'default',
  '高波动/高位风险': 'red',
  '震荡观察': 'orange',
  '低位回补观察': 'cyan',
  '中位稳健': 'green',
  '数据不足弃权': 'default',
  low: 'green',
  medium: 'gold',
  high: 'red',
  abstain: 'default',
}

export function ForecastBandBadge({ snap }) {
  if (!snap) return null
  const label = snap.qualitative_signal || snap.risk_tier || '数据不足暂不出具区间'
  const band = (snap.raw_q10_ref != null && snap.raw_q90_ref != null)
    ? `参考总分 ${snap.raw_q10_ref} ~ ${snap.raw_q90_ref}（中位 ${snap.raw_q50_ref ?? '—'}）`
    : (snap.w_q10 != null && snap.w_q90 != null)
      ? `超线区间 ${snap.w_q10} ~ ${snap.w_q90}（中位 ${snap.w_q50 ?? '—'}）`
      : (snap.abstain_reason || '数据不足弃权')
  const probTail = (snap.p_boom != null || snap.p_bust != null)
    ? ` · ↑暴热${((Number(snap.p_boom || 0)) * 100).toFixed(1)}%/↓爆冷${((Number(snap.p_bust || 0)) * 100).toFixed(1)}%`
    : ''
  return (
    <Tag color={SIGNAL_COLOR[label] || SIGNAL_COLOR[snap.risk_tier] || 'default'} data-testid="forecast-band-badge">
      2027 {label} · {band}{probTail}
    </Tag>
  )
}

export { SIGNAL_COLOR }
