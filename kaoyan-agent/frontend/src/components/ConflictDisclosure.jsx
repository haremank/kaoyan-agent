import React from 'react'
import { AlertTriangle, CheckCircle2 } from 'lucide-react'

// Structured dual-source conflict card: shows both claims, authority tier, cycle & resolution reason.
export default function ConflictDisclosure({ conflict }) {
  if (!conflict) return null
  const {
    status = 'conflict_disclose_both',
    fieldLabel = '关键口径',
    candidates = [],
    winner = null,
    reason = '',
  } = conflict
  if (!Array.isArray(candidates) || candidates.length === 0) return null

  const unresolved = status === 'conflict_disclose_both' || !winner
  return (
    <aside
      className={`ky-conflict-card ${unresolved ? 'is-unresolved' : 'is-resolved'}`}
      data-testid="conflict-disclosure"
      role="note"
      aria-label={`${fieldLabel} 双源证据核对`}
    >
      <div className="ky-conflict-head">
        {unresolved ? <AlertTriangle size={14} className="ky-ic" /> : <CheckCircle2 size={14} className="ky-ic" />}
        <strong>
          {unresolved ? `${fieldLabel} 存在双源冲突（已并列披露）` : `${fieldLabel} 已按权威度与周期裁决`}
        </strong>
      </div>
      <div className="ky-conflict-grid">
        {candidates.map((c, idx) => {
          const isWin = winner && (c.source_id === winner || c.id === winner)
          return (
            <div key={c.source_id || idx} className={`ky-conflict-item ${isWin ? 'is-winner' : ''}`}>
              <div className="ky-conflict-meta">
                <span className="ky-conflict-tier">{c.channel || c.tier || 'source'}</span>
                {c.cycle != null && <span className="ky-conflict-cycle">{c.cycle} 周期</span>}
                {isWin && <span className="ky-conflict-win">采信</span>}
              </div>
              <div className="ky-conflict-val ky-num">{String(c.value ?? '—')}</div>
              {c.doc_ref && <div className="ky-conflict-ref">{c.doc_ref}</div>}
            </div>
          )
        })}
      </div>
      {reason && <div className="ky-conflict-reason">裁决依据：{reason}</div>}
    </aside>
  )
}
