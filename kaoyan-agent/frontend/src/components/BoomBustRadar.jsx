// 2027 爆冷 / 爆热 / 波动概率筛选榜（GET /api/forecast/rankings）
import { useEffect, useMemo, useState } from 'react'
import { Alert, Button, Modal, Segmented, Select, Switch, Table, Tag, Tooltip } from 'antd'
import { Calculator, Flame, Snowflake, Activity } from 'lucide-react'
import EChartsBox from './EChartsBox'
import * as echarts from 'echarts/core'
import { ScatterChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, LegendComponent, MarkLineComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { buildBoomBustQuadrantOption } from '../charts/optionBuilders'
import { ky } from '../lib/client'
import { useIsMobile } from '../hooks/useIsMobile'

echarts.use([ScatterChart, GridComponent, TooltipComponent, LegendComponent, MarkLineComponent, CanvasRenderer])

const PREFIX_OPTS = [
  { value: '', label: '全部学科门类' },
  { value: '08', label: '08 工学全类' },
  { value: '0854', label: '0854 电子信息 (专硕)' },
  { value: '0812', label: '0812 计算机科学与技术' },
  { value: '0835', label: '0835 软件工程' },
  { value: '0839', label: '0839 网络空间安全' },
  { value: '0251', label: '0251 金融专硕' },
  { value: '0351', label: '0351 法律硕士' },
  { value: '0451', label: '0451 教育硕士' },
  { value: '0552', label: '0552 新闻与传播' },
  { value: '10', label: '10 医学门类' },
  { value: '1251', label: '1251 工商管理 (199)' },
  { value: '1253', label: '1253 会计专硕 (MPAcc)' },
]

const TIER_OPTS = [
  { value: '', label: '不限层次' },
  { value: '985', label: '985 高校' },
  { value: '211', label: '211 及以上' },
  { value: 'dycl', label: '双一流' },
  { value: 'self_line', label: '34 所自划线' },
]

const AREA_OPTS = [
  { value: '', label: 'A/B 区不限' },
  { value: 'A', label: '仅 A 区' },
  { value: 'B', label: '仅 B 区' },
]

const MODE_OPTS = [
  { value: 'bust', label: <span><Snowflake size={12} className="ky-ic" /> 爆冷榜（有降分空间）</span> },
  { value: 'boom', label: <span><Flame size={12} className="ky-ic" /> 暴热榜（有涨分风险）</span> },
  { value: 'volatile', label: <span><Activity size={12} className="ky-ic" /> 大起大落预警榜（波动大）</span> },
]

export default function BoomBustRadar({
  open,
  onClose,
  onSimulate,
  onAsk,
  initialMode = 'bust',
  initialExam408 = false,
  initialMajorPrefix = '',
  initialTier = '',
  initialArea = '',
}) {
  const [mode, setMode] = useState(initialMode)
  const [only408, setOnly408] = useState(initialExam408)
  const [majorPrefix, setMajorPrefix] = useState(initialMajorPrefix)
  const [tier, setTier] = useState(initialTier)
  const [area, setArea] = useState(initialArea)
  const [excludeSwap, setExcludeSwap] = useState(true)
  const [excludeSuspect, setExcludeSuspect] = useState(true)
  const [busy, setBusy] = useState(false)
  const [data, setData] = useState(null)
  const [err, setErr] = useState('')
  const [ready, setReady] = useState(false)
  const isMobile = useIsMobile()   // S3：窄屏筛选栏纵向堆叠、Select 撑满、表格高度收窄
  useEffect(() => {
    if (!open) { setReady(false); return }
    setMode(initialMode)
    setOnly408(initialExam408)
    setMajorPrefix(initialMajorPrefix)
    setTier(initialTier)
    setArea(initialArea)
    setReady(true)
  }, [open, initialMode, initialExam408, initialMajorPrefix, initialTier, initialArea])
  const [isDark, setIsDark] = useState(
    () => typeof document !== 'undefined' && document.documentElement?.dataset?.theme === 'dark',
  )
  useEffect(() => {
    if (typeof MutationObserver === 'undefined' || typeof document === 'undefined') return undefined
    const el = document.documentElement
    const obs = new MutationObserver(() => setIsDark(el.dataset?.theme === 'dark'))
    obs.observe(el, { attributes: true, attributeFilter: ['data-theme'] })
    return () => obs.disconnect()
  }, [])
  const quadrantOpt = useMemo(
    () => buildBoomBustQuadrantOption(data?.items || [], { dark: isDark, isMobile }),
    [data, isDark, isMobile],
  )
  const onChartEvents = useMemo(() => ({
    click: (params) => {
      const r = params?.data?.raw
      if (r && onSimulate) {
        onSimulate({
          school: r.school_name,
          major_code: r.major_code,
          major_name: r.major_name,
          full_score: r.full_score_scale,
          yuanxian: r.raw_q50_ref,
        })
      }
    },
  }), [onSimulate])

  useEffect(() => {
    if (!open || !ready) return undefined
    let alive = true
    setBusy(true)
    setErr('')
    const p = new URLSearchParams({
      mode,
      limit: '20',
      exclude_abstain: 'true',
      exclude_swap: excludeSwap ? 'true' : 'false',
      exclude_suspect: excludeSuspect ? 'true' : 'false',
    })
    if (only408) p.set('exam_408', 'true')
    if (majorPrefix) p.set('major_prefix', majorPrefix)
    if (tier) p.set('tier', tier)
    if (area) p.set('province_area', area)

    const ac = new AbortController()
    ky(`/api/forecast/rankings?${p.toString()}`, { signal: ac.signal })
      .then(async (r) => {
        const j = await r.json().catch(() => ({}))
        if (!r.ok) throw new Error(j?.detail || `HTTP ${r.status}`)
        return j
      })
      .then((j) => { if (alive) setData(j) })
      .catch((e) => { if (alive && e?.name !== 'AbortError') setErr(e?.message || '加载失败') })
      .finally(() => { if (alive) setBusy(false) })
    return () => { alive = false; ac.abort() }
  }, [open, ready, mode, only408, majorPrefix, tier, area, excludeSwap, excludeSuspect])

  const cols = [
    {
      title: '#',
      dataIndex: 'rank',
      width: 44,
      align: 'center',
      render: (v) => <Tag color={v <= 3 ? 'blue' : 'default'}>{v}</Tag>,
    },
    {
      title: '院校与专业',
      key: 'prog',
      width: 220,
      render: (_, r) => (
        <div>
          <div style={{ fontWeight: 600 }}>
            {r.school_name}{' '}
            {(r.school_tiers || []).slice(0, 2).map((t) => (
              <Tag key={t} color={t === '985' ? 'gold' : 'blue'} style={{ marginRight: 2 }}>{t}</Tag>
            ))}
            <Tag>{r.nat_line_region}区</Tag>
          </div>
          <div style={{ fontSize: 12, color: 'var(--ky-text-sec, #666)' }}>
            {r.major_code} {r.major_name}
            {r.is_408 ? <Tag color="geekblue" style={{ marginLeft: 4 }}>408</Tag> : null}
          </div>
        </div>
      ),
    },
    {
      title: '降分 / 涨分概率',
      key: 'probs',
      width: 175,
      render: (_, r) => {
        const pu = r.p_bust != null ? (Number(r.p_bust) * 100).toFixed(1) : '—'
        const pb = r.p_boom != null ? (Number(r.p_boom) * 100).toFixed(1) : '—'
        return (
          <div>
            <div>
              <Tag color={mode === 'bust' ? 'cyan' : 'default'}>↓真爆冷 {pu}%</Tag>
              <Tag color={mode === 'boom' ? 'red' : 'default'}>↑真暴热 {pb}%</Tag>
            </div>
            <div style={{ fontSize: 11, marginTop: 2, color: 'var(--ky-text-muted)' }}>
              {r.raw_base_ref != null ? `常态 ${Math.round(r.raw_base_ref)}${r.w_sigma_eb != null ? `±${Math.round(r.w_sigma_eb)}` : ''} · ` : ''}
              {r.cold_reason || r.qualitative_signal || r.risk_tier}
              {r.mcda_forbid_safe ? ' · 禁保' : ''}
            </div>
          </div>
        )
      },
    },
    {
      title: '去年 → 2027 预测',
      key: 'band',
      width: 178,
      render: (_, r) => (
        <div style={{ fontSize: 12 }}>
          {r.raw_q10_ref != null && r.raw_q90_ref != null ? (
            <>
              <div>
                {r.latest_raw_ref != null ? `${r.latest_raw_ref} → ` : ''}
                <b>{r.raw_q50_ref}</b>
                {r.pred_delta != null ? (
                  <Tag
                    color={r.pred_delta <= -15 ? 'cyan' : (r.pred_delta >= 15 ? 'red' : 'default')}
                    style={{ marginLeft: 4, fontSize: 11 }}
                  >
                    {r.pred_delta > 0 ? `+${r.pred_delta}` : r.pred_delta}
                  </Tag>
                ) : null}
              </div>
              <div style={{ color: 'var(--ky-text-muted)' }}>区间 {r.raw_q10_ref}–{r.raw_q90_ref}（IQR {r.w_iqr}）</div>
            </>
          ) : (
            <div>超国家线 {r.w_q10}~{r.w_q90}（中位 {r.w_q50}）</div>
          )}
        </div>
      ),
    },
    {
      title: '动因与招简口径',
      key: 'drivers',
      render: (_, r) => (
        <div style={{ fontSize: 12 }}>
          {r.exam_subjects ? <div>科目：{r.exam_subjects}</div> : null}
          {r.plan_count_next != null || r.plan_count_latest != null ? (
            <div>
              名额：上期 {r.plan_count_latest ?? '—'} → 2027 {r.plan_count_next ?? '—'}
              {r.retest_ratio != null ? ` · 复录比 ${r.retest_ratio}` : ''}
            </div>
          ) : null}
          {(r.shock_drivers || []).slice(0, 2).map((d, i) => (
            <div key={i} style={{ color: 'var(--ky-text-muted)' }}>· {d}</div>
          ))}
        </div>
      ),
    },
    {
      title: '操作',
      key: 'act',
      width: onAsk && onSimulate ? 132 : 92,
      align: 'center',
      render: (_, r) => (
        <div style={{ display: 'inline-flex', gap: 4 }}>
          {onAsk ? (
            <Tooltip title="直发 AI 分析该专业预测与风险">
              <Button
                size="small"
                type="primary"
                ghost
                onClick={() => {
                  onAsk(`分析 ${r.school_name} ${r.major_code} ${r.major_name || ''} 2027 爆冷可能性与复试线预测区间`)
                  onClose?.()
                }}
              >
                详查
              </Button>
            </Tooltip>
          ) : null}
          {onSimulate ? (
            <Tooltip title="打开考分定位与复试加权模拟">
              <Button
                size="small"
                icon={<Calculator size={12} className="ky-ic" />}
                onClick={() => onSimulate({
                  school: r.school_name,
                  major_code: r.major_code,
                  major_name: r.major_name,
                  full_score: r.full_score_scale,
                  yuanxian: r.raw_q50_ref,
                })}
              >
                算分
              </Button>
            </Tooltip>
          ) : null}
        </div>
      ),
    },
  ]

  return (
    <Modal
      open={open}
      onCancel={onClose}
      footer={null}
      width={980}
      title="2027 真爆冷 / 暴热院校概率筛选榜（风险校准版）"
      data-testid="boom-bust-radar-modal"
    >
      <div style={{
        display: 'flex', flexWrap: 'wrap', gap: 10, marginBottom: 12, alignItems: 'center',
        ...(isMobile ? { flexDirection: 'column', alignItems: 'stretch' } : {}),
      }}>
        <Segmented size="small" value={mode} onChange={setMode} options={MODE_OPTS} />
        <span style={{ fontSize: 12 }}>
          仅 408 院校{' '}
          <Switch size="small" checked={only408} onChange={setOnly408} />
        </span>
        <Select size="small" style={{ width: isMobile ? '100%' : 170 }} value={majorPrefix} onChange={setMajorPrefix} options={PREFIX_OPTS} />
        <Select size="small" style={{ width: isMobile ? '100%' : 115 }} value={tier} onChange={setTier} options={TIER_OPTS} />
        <Select size="small" style={{ width: isMobile ? '100%' : 105 }} value={area} onChange={setArea} options={AREA_OPTS} />
        <span style={{ fontSize: 12 }}>
          剔除换课{' '}
          <Switch size="small" checked={excludeSwap} onChange={setExcludeSwap} />
        </span>
        {mode === 'bust' && (
          <span style={{ fontSize: 12 }}>
            滤除缩招/口径异常{' '}
            <Switch size="small" checked={excludeSuspect} onChange={setExcludeSuspect} />
          </span>
        )}
      </div>

      {err ? <Alert type="error" showIcon message={err} style={{ marginBottom: 10 }} /> : null}

      <div style={{ fontSize: 12, color: 'var(--ky-text-dim)', marginBottom: 8 }}>
        <b>口径说明：</b>
        {mode === 'bust'
          ? '真爆冷 = 低于本校近几年常态波动下沿（已剔除单纯高位回落）'
          : (mode === 'boom'
            ? '真暴热 = 高于本校近几年常态波动上沿（高分撞车风险较高）'
            : '双尾剧震 = 预测分数区间跨度最大（分数线起伏剧烈）')}
        {' · '}共命中 <b>{data?.total_matched ?? 0}</b> 个有效单元
        {mode === 'bust' && excludeSuspect && data?.suspect_skipped > 0
          ? `（已滤除 ${data.suspect_skipped} 个缩招/极小名额/口径跳变异常）`
          : ''}
      </div>

      {quadrantOpt ? (
        <div style={{ marginBottom: 10, border: '1px solid var(--ky-border, #e5e7eb)', borderRadius: 8, padding: '4px 6px' }} data-testid="boom-bust-quadrant">
          <EChartsBox
            echarts={echarts}
            option={quadrantOpt}
            notMerge
            onEvents={onChartEvents}
            style={{ height: 220, width: '100%' }}
          />
        </div>
      ) : null}

      <Table
        rowKey={(r) => `${r.university_id}-${r.major_code}-${r.subject_scheme}`}
        size="small"
        loading={busy}
        columns={cols}
        dataSource={data?.items || []}
        pagination={false}
        // 窄屏：表格高度限制在半个动态视口内，给上方筛选栏/图例留出空间（dvh 随地址栏收起自适应）
        scroll={isMobile ? { x: 'max-content', y: 'min(440px, 50dvh)' } : { x: 760, y: 440 }}
      />
    </Modal>
  )
}
