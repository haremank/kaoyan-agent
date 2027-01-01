import React, { useMemo, useState } from 'react'
import { ExternalLink, ArrowRight, Sparkles, Compass } from 'lucide-react'
import { _safeUrl } from '../lib/client'

const BUCKET_TONE = {
  '冲': { label: '冲刺', cls: 'is-rush' },
  '稳': { label: '稳妥', cls: 'is-stable' },
  '保': { label: '保底', cls: 'is-safe' },
}

function RecommendBoard({ board, onFollowup }) {
  const items = useMemo(() => (Array.isArray(board?.items) ? board.items : []), [board])
  const [bucketTab, setBucketTab] = useState('全部')
  if (!items.length) return null

  const filtered = bucketTab === '全部' ? items : items.filter((it) => it.bucket === bucketTab)
  const tabs = ['全部', '冲', '稳', '保']

  return (
    <section className="ky-rec-board" aria-label="冲稳保智能择校看板">
      <div className="ky-board-head">
        <div className="ky-board-title">
          <Sparkles size={15} className="ky-ic" />
          <span>MCDA 冲稳保候选看板（{items.length} 所）</span>
        </div>
        <div className="ky-board-tabs" role="tablist" aria-label="按冲稳保分档筛选">
          {tabs.map((tb) => {
            const cnt = tb === '全部' ? items.length : items.filter((x) => x.bucket === tb).length
            return (
              <button
                key={tb}
                type="button"
                role="tab"
                aria-selected={bucketTab === tb}
                className={`ky-board-tab ${bucketTab === tb ? 'is-active' : ''}`}
                onClick={() => setBucketTab(tb)}
              >
                {tb === '全部' ? '全部' : (BUCKET_TONE[tb]?.label || tb)} ({cnt})
              </button>
            )
          })}
        </div>
      </div>
      <div className="ky-rec-grid">
        {filtered.map((it, idx) => {
          const tone = BUCKET_TONE[it.bucket] || BUCKET_TONE['稳']
          const url = _safeUrl(it.url)
          const dVal = Number(it.delta)
          const dText = Number.isFinite(dVal) ? (dVal > 0 ? `+${dVal} 分` : `${dVal} 分`) : '—'
          return (
            <article key={`${it.school}-${it.major_code}-${idx}`} className="ky-rec-card">
              <div className="ky-rec-top">
                <div className="ky-rec-name">
                  <strong>{it.school}</strong>
                  <span className="ky-rec-code">{it.major_code}</span>
                </div>
                <span className={`ky-rec-badge ${tone.cls}`}>{tone.label}</span>
              </div>
              <div className="ky-rec-metrics">
                <div><span>MCDA 分</span><b className="ky-num">{it.score}</b></div>
                <div><span>预估分差</span><b className="ky-num">{dText}</b></div>
                <div><span>院线中位</span><b className="ky-num">{it.median_line ?? '—'}</b></div>
                <div><span>2027 名额</span><b className="ky-num">{it.quota != null ? `${it.quota}人` : '未公布'}</b></div>
                <div><span>复录比</span><b className="ky-num">{it.retest_ratio ?? '—'}</b></div>
                <div><span>风险分档</span><b>{it.qualitative_signal || it.risk_tier || '常规'}</b></div>
                {(it.p_boom != null || it.p_bust != null) && (
                  <div><span>暴热 / 爆冷</span><b className="ky-num">{`${it.p_boom != null ? Math.round(Number(it.p_boom) * 1000) / 10 : '—'}% / ${it.p_bust != null ? Math.round(Number(it.p_bust) * 1000) / 10 : '—'}%`}</b></div>
                )}
              </div>
              <div className="ky-rec-foot">
                {url ? (
                  <a className="ky-rec-link" href={url} target="_blank" rel="noreferrer">
                    <span>官方证据</span>
                    <ExternalLink size={12} className="ky-ic" />
                  </a>
                ) : (
                  <span className="ky-rec-nolink">库内面板行</span>
                )}
                {onFollowup && (
                  <button
                    type="button"
                    className="ky-rec-follow"
                    onClick={() => onFollowup(`${it.school} ${it.major_code} 近几年复试线、2027招生计划与预测区间分别是多少？`)}
                  >
                    <span>追问详情</span>
                    <ArrowRight size={12} className="ky-ic" />
                  </button>
                )}
              </div>
            </article>
          )
        })}
      </div>
    </section>
  )
}

function FrontierBoard({ board, onFollowup }) {
  const items = useMemo(() => (Array.isArray(board?.items) ? board.items : []), [board])
  const [kind, setKind] = useState('all')
  if (!items.length) return null

  const filtered = kind === 'all' ? items : items.filter((x) => x.kind === kind)
  const changeN = items.filter((x) => x.kind === 'change').length
  const newN = items.filter((x) => x.kind === 'new').length

  return (
    <section className="ky-fr-board" aria-label="前沿动态变动卡片">
      <div className="ky-board-head">
        <div className="ky-board-title">
          <Compass size={15} className="ky-ic" />
          <span>前沿动态明细（{items.length} 条）</span>
        </div>
        <div className="ky-board-tabs" role="tablist" aria-label="按动态类型筛选">
          <button type="button" role="tab" aria-selected={kind === 'all'}
                  className={`ky-board-tab ${kind === 'all' ? 'is-active' : ''}`}
                  onClick={() => setKind('all')}>
            全部 ({items.length})
          </button>
          {changeN > 0 && (
            <button type="button" role="tab" aria-selected={kind === 'change'}
                    className={`ky-board-tab ${kind === 'change' ? 'is-active' : ''}`}
                    onClick={() => setKind('change')}>
              科目改考 ({changeN})
            </button>
          )}
          {newN > 0 && (
            <button type="button" role="tab" aria-selected={kind === 'new'}
                    className={`ky-board-tab ${kind === 'new' ? 'is-active' : ''}`}
                    onClick={() => setKind('new')}>
              2027 首见新开 ({newN})
            </button>
          )}
        </div>
      </div>
      <div className="ky-fr-list">
        {filtered.slice(0, 12).map((it, idx) => {
          const url = _safeUrl(it.url)
          return (
            <div key={`${it.school}-${it.major_code}-${idx}`} className="ky-fr-row">
              <div className="ky-fr-main">
                <span className={`ky-fr-kind ${it.kind === 'new' ? 'is-new' : 'is-change'}`}>
                  {it.kind === 'new' ? '2027 新开' : (it.change_type || '改考变动')}
                </span>
                <strong>{it.school} {it.major_code}</strong>
                {it.major_name && <span className="ky-fr-major">{it.major_name}</span>}
                {it.years && <span className="ky-fr-yr">[{it.years}]</span>}
              </div>
              <div className="ky-fr-sigs">
                {it.from_sig && <span className="ky-sig-old">{it.from_sig}</span>}
                {it.from_sig && it.to_sig && <ArrowRight size={12} className="ky-ic" />}
                {it.to_sig && (
                  <span className={`ky-sig-new ${it.to_sig.includes('408') ? 'is-408' : ''}`}>
                    {it.to_sig}
                  </span>
                )}
                {url && (
                  <a className="ky-rec-link" href={url} target="_blank" rel="noreferrer" aria-label="查看官方源">
                    <ExternalLink size={12} className="ky-ic" />
                  </a>
                )}
                {onFollowup && (
                  <button
                    type="button"
                    className="ky-rec-follow"
                    onClick={() => onFollowup(`${it.school} ${it.major_code} 2027 考试科目与近年复试线是多少？`)}
                  >
                    追问
                  </button>
                )}
              </div>
            </div>
          )
        })}
      </div>
    </section>
  )
}

function ChartBoards({ charts, onFollowup }) {
  if (!Array.isArray(charts) || !charts.length) return null
  const boards = charts.filter((c) => c && c.board && c.board.kind)
  if (!boards.length) return null
  return (
    <div className="ky-chart-boards">
      {boards.map((c, idx) => {
        if (c.board.kind === 'recommend') {
          return <RecommendBoard key={`rec-${idx}`} board={c.board} onFollowup={onFollowup} />
        }
        if (c.board.kind === 'frontier') {
          return <FrontierBoard key={`fr-${idx}`} board={c.board} onFollowup={onFollowup} />
        }
        return null
      })}
    </div>
  )
}

export default React.memo(ChartBoards)
