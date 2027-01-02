// R2-F.1：考分定位 + 复试加权模拟 + 08* 只读预测风险区间（GET /api/forecast + /api/program-detail）
import React, { useEffect, useMemo, useState } from 'react'
import { Alert, Button, Drawer, InputNumber, Slider, Tag } from 'antd'
import { ky } from '../lib/client'
import { ForecastBandBadge, SIGNAL_COLOR } from './ForecastBandBadge'

// 兼容旧引用：ForecastBandBadge 已抽到独立文件（避免首屏拖入整个 ScoreSimulator chunk）
export { ForecastBandBadge }

export default function ScoreSimulator({
  open,
  onClose,
  record,
  forecastEnabled = false,
}) {
  const [forecast, setForecast] = useState(null)
  const [detail, setDetail] = useState(null)
  const [subs, setSubs] = useState(null)
  const [subsBusy, setSubsBusy] = useState(false)
  const [busy, setBusy] = useState(false)
  const [initScore, setInitScore] = useState(360)
  const inferredScale = (record?.full_score ?? record?.initial_full_score
    ?? ((record?.exam_scheme_key === '199' || record?.exam_scheme_key === '300') ? 300 : 500))
  const [fullScore, setFullScore] = useState(Number(inferredScale) || 500)
  const [retestWeight, setRetestWeight] = useState(30)
  const [assumedRetestAvg, setAssumedRetestAvg] = useState(80)

  const school = record?.school || ''
  const mc = record?.major_code || ''
  const latestLine = Number(record?.yuanxian ?? record?.total ?? 0) || null

  useEffect(() => {
    setFullScore(Number(inferredScale) || 500)
  }, [inferredScale, school, mc])

  useEffect(() => {
    if (!open || !school) return undefined
    let alive = true
    setBusy(true)
    setSubs(null)
    const tasks = [
      ky(`/api/program-detail?school=${encodeURIComponent(school)}&major_code=${encodeURIComponent(mc)}`)
        .then(r => (r.ok ? r.json() : null)).catch(() => null),
    ]
    if (forecastEnabled && mc) {
      tasks.push(
        ky(`/api/forecast?school=${encodeURIComponent(school)}&major_code=${encodeURIComponent(mc)}`)
          .then(r => (r.ok ? r.json() : null)).catch(() => null),
      )
    } else {
      tasks.push(Promise.resolve(null))
    }
    Promise.all(tasks).then(([det, fc]) => {
      if (!alive) return
      setDetail(det)
      setForecast(fc)
      const fcScale = Number(fc?.items?.[0]?.full_score_scale || 0)
      if (fcScale === 300 || fcScale === 500) setFullScore(fcScale)
      const cap = fcScale || Number(inferredScale) || 500
      const fallbackInit = cap === 300 ? 200 : 350
      setInitScore(latestLine ? Math.min(cap, Math.max(0, latestLine + 10)) : fallbackInit)
    }).finally(() => { if (alive) setBusy(false) })
    return () => { alive = false }
  }, [open, school, mc, forecastEnabled, latestLine]) // eslint-disable-line react-hooks/exhaustive-deps

  const admTop = detail?.admission?.[0] || null
  const snap = forecast?.items?.[0] || null

  const subsAbortRef = React.useRef(null)
  useEffect(() => {
    return () => { subsAbortRef.current?.abort() }
  }, [school, mc, open])

  const loadSubstitutes = () => {
    if (!mc) return
    subsAbortRef.current?.abort()
    const ac = new AbortController()
    subsAbortRef.current = ac
    const reqKey = `${school}|${mc}`
    setSubsBusy(true)
    ky(`/api/substitutes?school=${encodeURIComponent(school)}&major_code=${encodeURIComponent(mc)}&limit=6`, { signal: ac.signal })
      .then(r => (r.ok ? r.json() : null))
      .then(d => {
        if (!ac.signal.aborted && reqKey === `${school}|${mc}` && d) setSubs(d)
      })
      .catch(() => null)
      .finally(() => { if (!ac.signal.aborted) setSubsBusy(false) })
  }

  const sim = useMemo(() => {
    const w1 = (100 - retestWeight) / 100
    const w2 = retestWeight / 100
    const gap = latestLine != null ? Math.round((initScore - latestLine) * 10) / 10 : null
    // 初试按用户确认的满分制换算百分制（0-100）；无录取中位/最低时按满分制 4%（300→+12, 500→+20）兜底估算。
    const admTarget = admTop?.admitted_median ?? admTop?.admitted_min ?? null
    const effOffset = fullScore === 300 ? 12 : 20
    const effTarget = admTarget != null
      ? Number(admTarget)
      : (latestLine != null ? Math.min(fullScore, latestLine + effOffset) : null)
    const baselineComp = effTarget != null && fullScore > 0
      ? (effTarget / fullScore) * 100 * w1 + assumedRetestAvg * w2
      : null
    let neededRetest = null
    if (baselineComp != null && w2 > 0 && fullScore > 0) {
      const initPct = (initScore / fullScore) * 100
      neededRetest = Math.round(((baselineComp - initPct * w1) / w2) * 10) / 10
    }
    return { gap, neededRetest, admTarget, effTarget }
  }, [initScore, fullScore, retestWeight, assumedRetestAvg, latestLine, admTop])

  return (
    <Drawer
      title={`考分定位与复试模拟器 · ${school} ${mc || ''}`.trim()}
      open={open}
      onClose={onClose}
      width="min(460px, 100vw)"
      data-testid="score-simulator-drawer"
    >
      {busy && <div className="ky-hint">加载院线、录取与预测区间中…</div>}
      {!busy && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div>
            <div style={{ fontWeight: 600, marginBottom: 6 }}>2027 志愿风险体检卡（全 14 门类）</div>
            {snap ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                <div><ForecastBandBadge snap={snap} /></div>
                {(snap.p_boom != null || snap.p_bust != null) && (
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }} data-testid="forecast-boom-bust-probs">
                    {snap.p_boom != null && (
                      <Tag color={Number(snap.p_boom) >= 0.30 ? 'red' : 'default'}>
                        真暴热(超常态上沿) {(Number(snap.p_boom) * 100).toFixed(1)}%
                      </Tag>
                    )}
                    {snap.p_bust != null && (
                      <Tag color={Number(snap.p_bust) >= 0.30 ? 'cyan' : 'default'}>
                        真爆冷(破常态下沿) {(Number(snap.p_bust) * 100).toFixed(1)}%
                      </Tag>
                    )}
                    <span style={{ fontSize: 11, color: 'var(--ky-text-muted)' }}>
                      {snap.boom_bust_note || '基于历年同门类走势校准估算，仅供参考'}
                    </span>
                  </div>
                )}
                <div style={{ fontSize: 12, color: 'var(--ky-text-muted)', display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                  {snap.plan_count_next != null && <span>2027计划 {snap.plan_count_next}人</span>}
                  {snap.exempt_ratio != null && <span>推免占比 {Math.round(snap.exempt_ratio * 100)}%</span>}
                  {snap.retest_ratio != null && <span>最近复录比 {snap.retest_ratio}</span>}
                  {snap.admitted_avg != null && <span>录取均分 {snap.admitted_avg}</span>}
                  {snap.subj_change_2027 && <Tag color="red">2027改考：{snap.subj_change_2027}</Tag>}
                </div>
                {(snap.shock_drivers || []).length > 0 && (
                  <ul style={{ margin: '4px 0 0 16px', padding: 0, fontSize: 12, color: 'var(--ky-text-muted)' }}>
                    {snap.shock_drivers.map((d, i) => <li key={i}>{d}</li>)}
                  </ul>
                )}
              </div>
            ) : (
              <Tag>{forecastEnabled ? '暂无该专业预测快照（可参考下方静态测算）' : '预测引擎未开启'}</Tag>
            )}
          </div>

          {mc && (
            <div style={{ border: '1px solid var(--ky-border)', borderRadius: 8, padding: 10 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <span style={{ fontWeight: 600, fontSize: 13 }}>同初试科目平替备选</span>
                <Button size="small" loading={subsBusy} onClick={loadSubstitutes}>
                  {subs ? '刷新平替' : '一键查找同科目院校'}
                </Button>
              </div>
              {subs?.items?.length > 0 && (
                <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 6, fontSize: 12 }}>
                  {subs.items.map((it) => (
                    <div key={`${it.school}|${it.major_code}`} style={{ display: 'flex', justifyContent: 'space-between', borderBottom: '1px dashed var(--ky-border)', paddingBottom: 4 }}>
                      <span>
                        <b>{it.school}</b> {it.major_code} {it.major_name || ''}
                        {it.qualitative_signal ? <Tag style={{ marginLeft: 4 }} color={SIGNAL_COLOR[it.qualitative_signal] || 'default'}>{it.qualitative_signal}</Tag> : null}
                      </span>
                      <span style={{ color: 'var(--ky-text-muted)' }}>
                        {it.retest_line ? `线${it.retest_line}` : ''} · {it.plan_count_2027 ? `拟招${it.plan_count_2027}` : ''}
                      </span>
                    </div>
                  ))}
                  <div style={{ color: 'var(--ky-text-muted)', fontSize: 11 }}>{subs.disclaimer}</div>
                </div>
              )}
              {subs && (!subs.items || subs.items.length === 0) && (
                <div style={{ fontSize: 12, color: 'var(--ky-text-muted)', marginTop: 6 }}>暂未匹配到同科目相近院校。</div>
              )}
            </div>
          )}

          <div style={{ border: '1px solid var(--ky-border)', borderRadius: 8, padding: 12 }}>
            <div style={{ marginBottom: 8 }}>
              <span>初试满分制：</span>
              <InputNumber min={100} max={800} step={50} value={fullScore} onChange={v => {
                const next = Number(v || 500)
                setFullScore(next)
                setInitScore(s => Math.min(next, Math.max(0, s)))
              }} />
              <span style={{ marginLeft: 8, color: 'var(--ky-text-muted)' }}>默认 500（自动识别管综 300，也可手动调整）</span>
            </div>
            <div style={{ marginBottom: 8 }}>
              <span>预估初试总分（满分 {fullScore}）：</span>
              <InputNumber min={0} max={fullScore} value={initScore} onChange={v => setInitScore(Number(v || 0))} />
            </div>
            <div style={{ marginBottom: 8 }}>
              <span>假设复试权重（{retestWeight}%）：</span>
              <Slider min={20} max={50} step={5} value={retestWeight} onChange={setRetestWeight} />
            </div>
            <div style={{ marginBottom: 8 }}>
              <span>假设同类考生复试均分（{assumedRetestAvg} 分）：</span>
              <Slider min={60} max={95} step={1} value={assumedRetestAvg} onChange={setAssumedRetestAvg} />
            </div>
            <div style={{ fontSize: 13, lineHeight: 1.7 }}>
              <div>最近参考院线：<strong>{latestLine != null ? `${latestLine} 分` : '—'}</strong>
                {sim.gap != null && `（当前预估分差 ${sim.gap >= 0 ? '+' : ''}${sim.gap} 分）`}
              </div>
              <div>库内参考录取中位/最低：<strong>{sim.admTarget != null ? `${sim.admTarget} 分` : '暂缺（按参考线+20估算）'}</strong></div>
              <div>复试折算参考需达（百分制）：
                <strong>{sim.neededRetest == null ? '—' : (sim.neededRetest > 100 ? `不可行（需 ${sim.neededRetest} 分）` : (sim.neededRetest < 0 ? '已超过参考线（仍需过复试 60 分及格线）' : (sim.neededRetest < 60 ? `${sim.neededRetest} 分（复试低于 60 分通常一票否决，至少须 ≥60）` : `${sim.neededRetest} 分`)))}</strong>
              </div>
              <div style={{ fontSize: 11, color: 'var(--ky-text-muted)' }}>注：按「综合基线 = 参考初试占比×{100 - retestWeight}% + 假设复试均分({assumedRetestAvg})×{retestWeight}%」估算，仅供参考。</div>
            </div>
          </div>

          <Alert
            type="info"
            showIcon
            message="口径说明"
            description="本模拟器仅作静态比例推演参考；各校具体折算系数（如满分300/机试占比）请以目标院校当年复试细则为准。"
          />
        </div>
      )}
    </Drawer>
  )
}
