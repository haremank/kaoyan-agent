// R2-F.3 + W1：单校速览抬头卡（含预测体检、口径徽章与一键关注监控）
import React, { useState } from 'react'
import { Tag } from 'antd'
import { ky } from '../lib/client'
import { ForecastBandBadge } from './ForecastBandBadge'

export default function SchoolBriefCard({ card, onFollowup }) {
  const [followed, setFollowed] = useState(false)
  if (!card || !card.school) return null

  const subscribeThis = async () => {
    if (followed) return
    try {
      const res = await ky('/api/subscriptions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          kind: card.major_code ? 'school_major' : 'school',
          school: card.school,
          major_code: card.major_code || '',
          year: 2027,
        }),
      })
      if (res.ok) setFollowed(true)
    } catch {
      /* ignore network error */
    }
  }

  return (
    <div
      className="ky-brief-card"
      data-testid="school-brief-card"
      style={{
        border: '1px solid var(--ky-border, #e5e7eb)',
        borderRadius: 10,
        padding: '8px 12px',
        marginBottom: 8,
        fontSize: 12,
        display: 'flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        gap: 8,
      }}
    >
      <strong>{card.school}</strong>
      {card.major_code && <span>{card.major_code} {card.major_name || ''}</span>}
      {card.study_mode && <Tag>{card.study_mode}</Tag>}
      {card.year && <Tag color="blue">{card.year}年</Tag>}
      {card.yuanxian != null && <Tag color="geekblue">院线 {card.yuanxian} 分</Tag>}
      {card.w != null && <Tag color={card.w >= 0 ? 'green' : 'orange'}>超线 {card.w >= 0 ? '+' : ''}{card.w}</Tag>}
      {card.forecast && <ForecastBandBadge snap={card.forecast} />}
      <div style={{ marginLeft: 'auto', display: 'flex', gap: 6 }}>
        <button
          type="button"
          className="ky-suggest-chip"
          onClick={subscribeThis}
          disabled={followed}
        >
          {followed ? '已关注并监控' : '+ 关注并监控'}
        </button>
        {onFollowup && (
          <button
            type="button"
            className="ky-suggest-chip"
            onClick={() => onFollowup(`${card.school} ${card.major_code || ''} 近3年复试占比与学费`.trim())}
          >
            查复试/学费
          </button>
        )}
      </div>
    </div>
  )
}
