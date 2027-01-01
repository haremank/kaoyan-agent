// R50/R57: 只读分享页（复用 MarkdownBlock + ChartCard + 引用联动）。
import React, { lazy, Suspense, useEffect, useState } from 'react'
import MarkdownBlock from './MarkdownBlock'
import ChartBoards from './ChartBoards'
import WebImages from './WebImages'
import Citations from './Citations'
import { kyJson } from '../lib/client'

const ChartCard = lazy(() => import('../Chart.jsx'))

// ---------- R17：分享只读页（#/s/{sid}） ----------
function SharePage() {
  const [data, setData] = useState(null)
  const [err, setErr] = useState("")
  useEffect(() => {
    const sid = (location.hash.match(/#\/s\/(\w+)/) || [])[1]
    if (!sid) { setErr("链接无效"); return }
    kyJson(`/api/share/${sid}`, { public: true })
      .then(setData).catch(() => setErr("分享不存在或已过期"))
  }, [])
  if (err) return <div className="ky-share-err">{err}</div>
  if (!data) return null
  if (data.type === 'compare_v1') {
    const items = Array.isArray(data.items) ? data.items : []
    return (
      <div className="ky-share">
        <div className="ky-share-head">{data.title || '考研院校对比 · 分享快照'}</div>
        <div className="ky-share-notice" role="note">
          以下对比快照已剥离个人隐私输入，未经平台实时复核；数据与风险档位请以院校官方公告为准。
        </div>
        {data.notes && <p className="ky-share-notes">{data.notes}</p>}
        <div className="ky-bubble">
          <table>
            <thead>
              <tr>
                <th>院校</th><th>专业</th><th>年份</th><th>院线/总分</th><th>超国家线 W</th><th>风险档位(08*)</th>
              </tr>
            </thead>
            <tbody>
              {items.map((it, idx) => (
                <tr key={idx}>
                  <td>{it.school || '—'}</td>
                  <td>{[it.major_code, it.major_name].filter(Boolean).join(' ') || '—'}</td>
                  <td>{it.year ?? '—'}</td>
                  <td>{it.yuanxian ?? '—'}</td>
                  <td>{it.score_w != null ? it.score_w : (it.w_q50 != null ? `${it.w_q10 ?? ''}~${it.w_q90 ?? ''}` : '—')}</td>
                  <td>{it.risk_tier || it.abstain_reason || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <Citations citations={data.citations || []} msgId="share" />
      </div>
    )
  }
  const m = (data.messages || [])[0] || {}
  return (
    <div className="ky-share">
      <div className="ky-share-head">考研数据问答 · 分享快照</div>
      {/* R58E（T2-2）：分享内容由分享者生成，平台不背书——显著标注防内容冒充 */}
      <div className="ky-share-notice" role="note">
        以下内容由分享者生成，未经平台核实；数据请以院校官方公告为准。
      </div>
      <div className="ky-bubble" data-msgid="share" onClick={(e) => {
        const t = e.target.closest('[data-cite-idx]')
        if (t) {
          e.preventDefault()
          window.dispatchEvent(new CustomEvent('ky:cite-focus', {
            detail: { index: Number(t.dataset.citeIdx) - 1, msgId: 'share' },
          }))
        }
      }}>
        <MarkdownBlock text={m.text} />
      </div>
      {m.charts?.length > 0 && (
        <>
          <ChartBoards charts={m.charts} />
          <Suspense fallback={<div className="ky-chart ky-chart-skel" aria-hidden="true" />}>
            {m.charts.map((c, ci) => (
              <ChartCard key={ci} chart={c} citations={m.citations} msgId="share"
                         dark={document.documentElement.dataset.theme === 'dark'} />
            ))}
          </Suspense>
        </>
      )}
      <WebImages images={m.webimgs} />
      <Citations citations={m.citations} msgId="share" />
    </div>
  )
}

export default SharePage
