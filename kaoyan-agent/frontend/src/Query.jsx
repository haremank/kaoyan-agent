// ============================================================================
// R28 + FEAT-20261125-01 P2 + FACETS2 + REQ-1：独立全宽多维直查页 + 紧凑免滑表格
// ============================================================================
import { lazy, Suspense, useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { typedApi } from './lib/typedApi'
import {
  Alert, AutoComplete, Button, Input, message, Modal, Select, Segmented, Table, Tag,
} from 'antd'
import {
  Search, RotateCcw, GitCompareArrows, Sparkles, X, SlidersHorizontal, ChevronDown, ChevronUp,
  Calculator, History, Compass, Star, Flame,
} from 'lucide-react'
import { ky } from './lib/client'
import { useIsMobile } from './hooks/useIsMobile'

const ScoreSimulator = lazy(() => import('./components/ScoreSimulator'))
const CompareMatrix = lazy(() => import('./components/CompareMatrix'))
const SubjectChangeTimeline = lazy(() => import('./components/SubjectChangeTimeline'))
const AdjustRadar = lazy(() => import('./components/AdjustRadar'))
const BoomBustRadar = lazy(() => import('./components/BoomBustRadar'))

const YEAR_LABEL = '年份'
const LINE_LABEL = '院线'
const NATLINE_LABEL = '国家线'

const SCHEME_COLOR = {
  '11408': 'blue',
  '22408': 'cyan',
  '408_301': 'geekblue',
  '408_302': 'geekblue',
  '408_other': 'geekblue',
  'self': 'purple',
  '199': 'gold',
  '300': 'orange',
  'unknown': 'default',
}

export default function QueryPage({ onAskCompare }) {
  const isMobile = useIsMobile()
  const [rows, setRows] = useState([])
  const [total, setTotal] = useState(0)
  const [nSchools, setNSchools] = useState(0)
  const [painPoints, setPainPoints] = useState(null)
  const [busy, setBusy] = useState(false)
  const [advOpen, setAdvOpen] = useState(false)

  const { data: facets = null } = useQuery({
    queryKey: ['facets'],
    queryFn: async () => {
      const { data } = await typedApi.GET('/api/facets')
      return data ?? null
    },
    staleTime: 5 * 60_000,
  })
  const { data: features = {} } = useQuery({
    queryKey: ['features'],
    queryFn: async () => {
      const { data } = await typedApi.GET('/api/features')
      return data ?? {}
    },
    staleTime: 5 * 60_000,
  })

  const [schools, setSchools] = useState([])
  const [schoolSearch, setSchoolSearch] = useState('')
  const [major, setMajor] = useState('')
  const [majorCategories, setMajorCategories] = useState([])
  const [subjectTerm, setSubjectTerm] = useState('')
  const [regions, setRegions] = useState([])
  const [provinces, setProvinces] = useState([])
  const [provinceAreas, setProvinceAreas] = useState([])
  const [tier, setTier] = useState([])
  const [studyModes, setStudyModes] = useState([])
  const [durations, setDurations] = useState([])
  const [tuitionMin, setTuitionMin] = useState('')
  const [tuitionMax, setTuitionMax] = useState('')
  const [firstYearPreset, setFirstYearPreset] = useState(undefined)
  const [scoreKind, setScoreKind] = useState('raw') // raw | w
  const [scoreMin, setScoreMin] = useState('')
  const [scoreMax, setScoreMax] = useState('')
  const [yearFrom, setYearFrom] = useState('')
  const [yearTo, setYearTo] = useState('')

  const [options, setOptions] = useState([])
  const [majorOpts, setMajorOpts] = useState([])
  const [hint, setHint] = useState('')
  const [selectedKeys, setSelectedKeys] = useState([])
  const [selectedRows, setSelectedRows] = useState([])
  const [compareOpen, setCompareOpen] = useState(false)
  const [compareData, setCompareData] = useState(null)
  const [compareBusy, setCompareBusy] = useState(false)
  const [forecastsByKey, setForecastsByKey] = useState({})
  const [simRecord, setSimRecord] = useState(null)
  const [simOpen, setSimOpen] = useState(false)
  const [changesOpen, setChangesOpen] = useState(false)
  const [radarOpen, setRadarOpen] = useState(false)
  const [boomBustOpen, setBoomBustOpen] = useState(false)

  useEffect(() => {
    const kw = schoolSearch.trim()
    if (!kw) { setOptions([]); return }
    const ac = new AbortController()
    const timer = setTimeout(async () => {
      try {
        const r = await ky(`/api/schools?prefix=${encodeURIComponent(kw)}`, { signal: ac.signal })
        if (!r.ok) { setOptions([]); return }
        const body = await r.json()
        if (!ac.signal.aborted) {
          setOptions((body.matches || []).map((m) => ({
            value: m.school,
            label: m.school,
          })))
        }
      } catch (e) { if (e?.name !== 'AbortError') setOptions([]) }
    }, 250)
    return () => { clearTimeout(timer); ac.abort() }
  }, [schoolSearch])

  useEffect(() => {
    const kw = major.trim()
    if (!kw) { setMajorOpts([]); return }
    const ac = new AbortController()
    const timer = setTimeout(async () => {
      try {
        const r = await ky(`/api/majors?prefix=${encodeURIComponent(kw)}`, { signal: ac.signal })
        if (!r.ok) { setMajorOpts([]); return }
        const body = await r.json()
        if (!ac.signal.aborted) {
          setMajorOpts((body.matches || []).map((m) => ({
            value: m.code, label: `${m.code} ${m.name}`,
          })))
        }
      } catch (e) { if (e?.name !== 'AbortError') setMajorOpts([]) }
    }, 300)
    return () => { clearTimeout(timer); ac.abort() }
  }, [major])

  const buildParams = (overrideSchoolList) => {
    const p = new URLSearchParams()
    const scList = (overrideSchoolList !== undefined
      ? overrideSchoolList
      : (schools.length > 0 ? schools : (schoolSearch.trim() ? [schoolSearch.trim()] : []))
    ).map((x) => String(x || '').trim()).filter(Boolean)
    if (scList.length === 1) p.set('school', scList[0])
    else if (scList.length > 1) p.set('schools', scList.join(','))

    const mj = major.trim()
    if (mj) {
      if (/^\d{2,6}[A-Za-z0-9]{0,2}$/.test(mj)) p.set('major_code', mj)
      else p.set('major_keyword', mj)
    }
    if (majorCategories.length > 0) p.set('major_category', majorCategories.join(','))
    if (subjectTerm.trim()) p.set('subject_term', subjectTerm.trim())
    if (regions.length > 0) p.set('region', regions.join(','))
    if (provinces.length > 0) p.set('province', provinces.join(','))
    if (provinceAreas.length > 0) p.set('province_area', provinceAreas.join(','))
    if (Array.isArray(tier) && tier.length > 0) p.set('tier', tier.join(','))
    else if (typeof tier === 'string' && tier) p.set('tier', tier)
    if (studyModes.length > 0) p.set('study_mode', studyModes.join(','))
    if (durations.length > 0) p.set('duration', durations.join(','))
    if (tuitionMin.trim()) p.set('tuition_min', tuitionMin.trim())
    if (tuitionMax.trim()) p.set('tuition_max', tuitionMax.trim())
    if (firstYearPreset) {
      const [f0, f1] = String(firstYearPreset).split('-')
      if (f0) p.set('first_year_min', f0)
      if (f1) p.set('first_year_max', f1)
    }
    const smin = scoreMin.trim(), smax = scoreMax.trim()
    if (scoreKind === 'w') {
      if (smin) p.set('w_min', smin)
      if (smax) p.set('w_max', smax)
    } else {
      if (smin) p.set('score_min', smin)
      if (smax) p.set('score_max', smax)
    }
    if (yearFrom.trim()) p.set('year_from', yearFrom.trim())
    if (yearTo.trim()) p.set('year_to', yearTo.trim())
    p.set('limit', '100')
    return p
  }

  const search = async () => {
    const params = buildParams()
    if (Array.from(params.keys()).filter((k) => k !== 'limit').length === 0) {
      setHint('请至少填写或选择一个筛选条件（如院校、大区/省份、区域、培养方式、年制、学费、分数区间或科目）')
      return
    }
    setBusy(true)
    setSelectedKeys([])
    setSelectedRows([])
    try {
      const kw = schools.length === 0 ? schoolSearch.trim() : (schools.length === 1 ? schools[0].trim() : '')
      const hasOther = majorCategories.length > 0 || regions.length > 0 || provinces.length > 0
        || provinceAreas.length > 0 || (tier && tier.length > 0) || studyModes.length > 0
        || durations.length > 0 || tuitionMin.trim() || tuitionMax.trim()
        || subjectTerm.trim() || firstYearPreset
      const r = await ky(`/api/query?${params.toString()}`)
      let body = await r.json().catch(() => ({}))
      if (!r.ok) {
        setHint(body?.detail || `查询失败 (HTTP ${r.status})`)
        setRows([]); setTotal(0); setNSchools(0)
        return
      }
      if (body.subject_error) {
        if (body.subject_error === 'code_ambiguous') {
          setHint(`自命题科目码「${subjectTerm}」存在多校同名差异（如 ${(body.error_names || []).join('、')}），请改用科目名称（如运筹学）`)
        } else {
          const sug = (body.major_name_hits || []).map((x) => `${x.code} ${x.name}`).join('、')
          setHint(`未找到对应科目「${subjectTerm}」${sug ? `；相近专业：${sug}` : ''}`)
        }
        setRows([]); setTotal(0); setNSchools(0)
        return
      }
      if (kw && (body.rows || []).length === 0 && !hasOther) {
        const sr = await ky(`/api/schools?prefix=${encodeURIComponent(kw)}`)
        const matches = sr.ok ? ((await sr.json()).matches || []) : []
        const names = matches.map((m) => m.school)
        if (names.length > 1) {
          setHint(`「${kw}」命中 ${names.length} 所：${names.join('、')}`)
          const all = (await Promise.all(
            names.map((n) => ky(`/api/query?${buildParams([n]).toString()}`).then((x) => x.json())),
          )).flatMap((b) => b.rows || [])
          setRows(all); setTotal(all.length); setNSchools(names.length)
          return
        }
        if (names.length === 1) {
          setHint(`已展开为：${names[0]}`)
          const r2 = await ky(`/api/query?${buildParams([names[0]]).toString()}`)
          body = await r2.json()
        } else {
          setHint('')
        }
      } else {
        const tot = body.total ?? (body.rows || []).length
        const nsc = body.n_schools ?? new Set((body.rows || []).map((x) => x.school)).size
        const fyNote = body.first_year_note ? `（${body.first_year_note}）` : ''
        setHint(tot > (body.rows || []).length
          ? `共命中 ${nsc} 所院校 / ${tot} 条专业记录（当前展示前 ${(body.rows || []).length} 条）${fyNote}`
          : (tot > 0 ? `共命中 ${nsc} 所院校 / ${tot} 条专业记录${fyNote}` : `未找到符合条件的记录，建议放宽区间或更换条件${fyNote}`))
      }
      const list = body.rows || []
      setRows(list)
      setTotal(body.total ?? list.length)
      setNSchools(body.n_schools ?? new Set(list.map((x) => x.school)).size)
      setPainPoints(body.pain_points || null)
    } catch {
      setHint('查询失败，请稍后重试')
    } finally {
      setBusy(false)
    }
  }

  const resetFilters = () => {
    setSchools([])
    setSchoolSearch('')
    setMajor('')
    setMajorCategories([])
    setSubjectTerm('')
    setRegions([])
    setProvinces([])
    setProvinceAreas([])
    setTier([])
    setStudyModes([])
    setDurations([])
    setTuitionMin('')
    setTuitionMax('')
    setFirstYearPreset(undefined)
    setScoreMin('')
    setScoreMax('')
    setYearFrom('')
    setYearTo('')
    setHint('')
  }

  const runDeepCompare = async () => {
    const picks = selectedRows.length >= 2 ? selectedRows : rows.slice(0, 10)
    if (picks.length < 2) {
      setHint('请至少保留或勾选 2 条结果再做深度对比')
      return
    }
    setCompareBusy(true)
    setCompareOpen(true)
    try {
      const r = await ky('/api/compare', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          cross_subject: true,
          items: picks.map((x) => ({
            school: x.school,
            major_code: x.major_code,
            major_name: x.major_name,
            year: x.year,
            yuanxian: x.yuanxian,
            subjects: x.subjects,
            plan_subjects: x.plan_subjects,
            subject_combo: x.subject_combo,
            province: x.province,
            province_area: x.province_area,
          })),
        }),
      })
      const body = await r.json().catch(() => ({}))
      if (!r.ok) {
        setCompareData({ error: body?.detail || `对比请求失败 (HTTP ${r.status})` })
        setForecastsByKey({})
      } else {
        const compareItems = (body.groups || []).flatMap(g => g.items || []).slice(0, 12)
        if (features.forecast_api && compareItems.length) {
          try {
            const br = await ky('/api/forecast/batch', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                pairs: compareItems.map((it) => ({ school: it.school, major_code: it.major_code })),
              }),
            })
            if (br.ok) {
              const bj = await br.json()
              setForecastsByKey(bj?.items || {})
            } else {
              setForecastsByKey({})
            }
          } catch {
            setForecastsByKey({})
          }
        } else {
          setForecastsByKey({})
        }
        setCompareData(body)
      }
    } catch {
      setCompareData({ error: '对比分析请求失败' })
    } finally {
      setCompareBusy(false)
    }
  }

  const sendCompareToChat = () => {
    if (!onAskCompare) return
    const picks = selectedRows.length >= 2 ? selectedRows : rows.slice(0, 8)
    const names = Array.from(new Set(picks.map((r) => `${r.school}(${r.major_code})`))).slice(0, 8)
    const prompt = `请按考试科目（如 11408 与 22408 分组）深度对比以下院校专业，并标注跨专业/科目差异：${names.join('、')}`
    setCompareOpen(false)
    onAskCompare(prompt)
  }

  const categoryOpts = [
    ...(facets?.categories || []).map((c) => ({ value: c.id, label: `大类 · ${c.label}` })),
    ...(facets?.level1_majors || []).map((l) => ({ value: l.code, label: `门类 · ${l.code} ${l.name}` })),
  ]
  const regionOpts = (facets?.regions || []).map((r) => ({ value: r.name, label: r.name }))
  const provinceOpts = (facets?.provinces || []).map((p) => ({
    value: p.province,
    label: `${p.province}${p.area ? ` (${p.area}区)` : ''}`,
  }))
  const tierOpts = (facets?.tiers || ['985', '211', '双一流']).map((t) => ({ value: t, label: t }))
  const studyModeOpts = (facets?.study_modes || ['全日制', '非全日制']).map((s) => ({ value: s, label: s }))
  const durationOpts = (facets?.durations || [2, 2.5, 3, 4]).map((d) => ({
    value: String(Number.isInteger(Number(d)) ? Number(d) : d),
    label: `${Number.isInteger(Number(d)) ? Number(d) : d}年`,
  }))

  // 紧凑 6 列设计：桌面端（≥960px）完整适配视口宽度，无需横向滚动
  const cols = [
    {
      title: '院校', dataIndex: 'school', key: 'school', width: '17%',
      render: (v, r) => (
        <div className="ky-qt-cell">
          <div className="ky-qt-main">{v}</div>
          <div className="ky-qt-sub">
            {[r.province, r.province_area ? `${r.province_area}区` : '', ...(r.tier_tags || [])]
              .filter(Boolean).join(' · ')}
          </div>
        </div>
      ),
    },
    {
      title: '专业代码', dataIndex: 'major_code', key: 'major_code', width: '23%',
      render: (v, r) => (
        <div className="ky-qt-cell">
          <div className="ky-qt-main">
            <span>{r.major_name ? `${v} ${r.major_name}` : v}</span>
            {r.is_new_2027 ? <Tag color="green" className="ky-qt-tag">2027新开</Tag> : (
              r.first_seen_year ? <Tag className="ky-qt-tag">首见{r.first_seen_year}</Tag> : null
            )}
          </div>
          {r.direction_name ? <div className="ky-qt-sub">{r.direction_name}</div> : null}
        </div>
      ),
    },
    {
      title: '培养 · 学制 · 学费', dataIndex: 'study_mode', key: 'study_mode', width: '15%',
      render: (v, r) => (
        <div className="ky-qt-cell">
          <div className="ky-qt-main">
            {v ? <Tag color={v.includes('非全日制') && !v.includes('/') ? 'orange' : 'blue'} className="ky-qt-tag">{v}</Tag> : null}
            <span>{r.duration_summary || (v ? '' : '—')}</span>
          </div>
          <div className="ky-qt-sub">{r.tuition_summary || '学费待核'}</div>
        </div>
      ),
    },
    {
      title: '科目制式', dataIndex: 'exam_scheme_label', key: 'exam_scheme_label', width: '13%',
      render: (v, r) => (
        <Tag color={SCHEME_COLOR[r.exam_scheme_key] || 'default'} className="ky-qt-scheme">
          {v || r.subject_combo || '—'}
        </Tag>
      ),
    },
    {
      title: `${YEAR_LABEL} · ${LINE_LABEL}`, dataIndex: 'yuanxian', key: 'yuanxian', width: '14%', align: 'right',
      render: (v, r) => {
        const w = r.score_w
        const trend = w == null ? 'flat' : (w > 0 ? 'up' : 'down')
        return (
          <div className="ky-qt-cell ky-qt-cell-right">
            <div className="ky-qt-main ky-qt-num">
              {r.year ? `${r.year}年 · ` : ''}
              {v != null ? `${v}分${r.yuanxian_derived ? '(校)' : ''}` : '—'}
            </div>
            <div className="ky-qt-sub ky-qt-num">
              {r.natline != null ? `${NATLINE_LABEL} ${r.natline}` : ''}
              {w != null ? (
                <span className="ky-delta-pill" data-trend={trend} style={{ marginLeft: r.natline != null ? 5 : 0 }}>
                  {`${w > 0 ? '+' : ''}${w}`}
                </span>
              ) : (r.natline == null ? '—' : null)}
            </div>
          </div>
        )
      },
    },
    {
      title: '招生名额', dataIndex: 'quota', key: 'quota', width: '8%', align: 'right',
      render: (v) => <span className="ky-qt-num">{v != null ? `${v}人` : '—'}</span>,
    },
    ...(features.ui_simulator || features.forecast_api ? [{
      title: '操作', key: 'sim', width: '10%',
      render: (_, r) => (
        <span style={{ display: 'inline-flex', gap: 4 }}>
          <Button size="small" type="link" icon={<Calculator size={12} />}
                  onClick={() => { setSimRecord(r); setSimOpen(true) }}>
            测算
          </Button>
          <Button size="small" type="link" icon={<Star size={12} />}
                  onClick={() => subscribeRow(r)}>
            关注
          </Button>
        </span>
      ),
    }] : [{
      title: '关注', key: 'sub', width: '8%',
      render: (_, r) => (
        <Button size="small" type="link" icon={<Star size={12} />}
                onClick={() => subscribeRow(r)}>
          关注
        </Button>
      ),
    }]),
  ]

  const subscribeRow = async (r) => {
    const sch = String(r?.school || '').trim()
    if (!sch) return
    try {
      const res = await ky('/api/subscriptions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          kind: r.major_code ? 'school_major' : 'school',
          school: sch,
          major_code: String(r.major_code || ''),
          year: 2027,
        }),
      })
      if (res.ok) message.success(`已关注 ${sch} ${r.major_code || ''}`.trim())
      else message.error('关注失败')
    } catch {
      message.error('网络异常')
    }
  }

  const rowKeyFn = (r, i) => `${r.school || ''}|${r.major_code || ''}|${r.year || ''}|${r.study_mode || ''}|${r.direction_name || i}`

  const advActiveCount = [
    regions.length > 0,
    provinces.length > 0,
    provinceAreas.length > 0,
    Array.isArray(tier) ? tier.length > 0 : Boolean(tier),
    majorCategories.length > 0,
    studyModes.length > 0,
    durations.length > 0,
    Boolean(firstYearPreset),
    Boolean(scoreMin.trim() || scoreMax.trim()),
    Boolean(tuitionMin.trim() || tuitionMax.trim()),
    Boolean(yearFrom.trim() || yearTo.trim()),
  ].filter(Boolean).length

  const activePills = [
    schools.length > 0 && {
      key: 'schools',
      label: `院校: ${schools.join(' / ')}`,
      clear: () => { setSchools([]); setSchoolSearch('') },
    },
    majorCategories.length > 0 && { key: 'cat', label: `大类: ${majorCategories.join('/')}`, clear: () => setMajorCategories([]) },
    major.trim() && { key: 'major', label: `专业: ${major.trim()}`, clear: () => setMajor('') },
    subjectTerm.trim() && { key: 'sub', label: `科目: ${subjectTerm.trim()}`, clear: () => setSubjectTerm('') },
    regions.length > 0 && { key: 'reg', label: `大区: ${regions.join('/')}`, clear: () => setRegions([]) },
    provinces.length > 0 && { key: 'prov', label: `省份: ${provinces.join('/')}`, clear: () => setProvinces([]) },
    provinceAreas.length > 0 && { key: 'area', label: `区域: ${provinceAreas.map((a) => `${a}区`).join('/')}`, clear: () => setProvinceAreas([]) },
    tier?.length > 0 && { key: 'tier', label: `层级: ${tier.join('/')}`, clear: () => setTier([]) },
    studyModes.length > 0 && { key: 'sm', label: `培养方式: ${studyModes.join('/')}`, clear: () => setStudyModes([]) },
    durations.length > 0 && { key: 'dur', label: `年制: ${durations.map((d) => `${d}年`).join('/')}`, clear: () => setDurations([]) },
    (tuitionMin.trim() || tuitionMax.trim()) && {
      key: 'tuition',
      label: `学费: ${tuitionMin || '*'}–${tuitionMax || '*'}元/年`,
      clear: () => { setTuitionMin(''); setTuitionMax('') },
    },
    firstYearPreset && { key: 'fy', label: `首招: ${firstYearPreset}`, clear: () => setFirstYearPreset(undefined) },
    (scoreMin.trim() || scoreMax.trim()) && {
      key: 'score',
      label: `${scoreKind === 'w' ? '超国家线' : '总分'}: ${scoreMin || '*'}–${scoreMax || '*'}`,
      clear: () => { setScoreMin(''); setScoreMax('') },
    },
    (yearFrom.trim() || yearTo.trim()) && {
      key: 'year',
      label: `年份: ${yearFrom || '*'}–${yearTo || '*'}`,
      clear: () => { setYearFrom(''); setYearTo('') },
    },
  ].filter(Boolean)

  return (
    <div className="ky-query">
      <div className="ky-query-card">
        <div className="ky-query-bar">
          <Select mode="multiple" className="ky-q-cell ky-q-school" value={schools}
                  showSearch autoClearSearchValue optionLabelProp="value"
                  popupMatchSelectWidth={false}
                  onChange={(vals) => {
                    setSchools((vals || []).map((x) => x.trim()).filter(Boolean))
                    setSchoolSearch('')
                  }}
                  onSelect={() => setSchoolSearch('')}
                  searchValue={schoolSearch} onSearch={setSchoolSearch}
                  options={options} filterOption={false} allowClear maxTagCount="responsive"
                  placeholder="院校（输入校名/简称搜索）" />
          <AutoComplete className="ky-q-cell ky-q-major" value={major} onChange={setMajor} options={majorOpts}
                        allowClear placeholder="细分专业（081200 / 计算机）" />
          <Input className="ky-q-cell ky-q-subject" value={subjectTerm} onChange={(e) => setSubjectTerm(e.target.value)}
                 onPressEnter={search} allowClear placeholder="考试科目（408 / 11408）" />
          <div className="ky-q-bar-actions">
            <Button type="primary" icon={<Search size={14} className="ky-ic" />} loading={busy} onClick={search}>
              筛选查询
            </Button>
            <Button icon={<RotateCcw size={14} className="ky-ic" />} onClick={resetFilters}>
              清空
            </Button>
            <Button type="text" className={`ky-q-adv-toggle ${advOpen || advActiveCount > 0 ? 'is-on' : ''}`}
                    icon={<SlidersHorizontal size={14} className="ky-ic" />}
                    onClick={() => setAdvOpen((o) => !o)} aria-expanded={advOpen}>
              筛选维度{advActiveCount > 0 ? ` (${advActiveCount})` : ''}
              {advOpen ? <ChevronUp size={14} className="ky-ic" /> : <ChevronDown size={14} className="ky-ic" />}
            </Button>
          </div>
        </div>

        <div className={`ky-q-adv-collapse ${advOpen ? 'is-open' : ''}`} aria-hidden={!advOpen}>
          <div className="ky-q-adv-inner">
            <div className="ky-q-adv-group">
              <div className="ky-q-group-title">地域与院校</div>
              <div className="ky-q-group-fields">
                <Select mode="multiple" className="ky-q-cell" value={regions} onChange={setRegions}
                        options={regionOpts} allowClear maxTagCount="responsive" placeholder="大区（可多选）" />
                <Select mode="multiple" className="ky-q-cell" value={provinces} onChange={setProvinces}
                        options={provinceOpts} allowClear showSearch optionFilterProp="label" maxTagCount="responsive"
                        placeholder="省份（可多选）" />
                <Select mode="multiple" className="ky-q-cell" value={provinceAreas} onChange={setProvinceAreas}
                        options={[{ value: 'A', label: 'A区' }, { value: 'B', label: 'B区' }]}
                        allowClear maxTagCount="responsive" placeholder="国家线区域（A/B区）" />
                <Select mode="multiple" className="ky-q-cell" value={tier} onChange={setTier}
                        options={tierOpts} allowClear maxTagCount="responsive" placeholder="院校层级（985/211/双一流）" />
              </div>
            </div>

            <div className="ky-q-adv-group">
              <div className="ky-q-group-title">专业与培养</div>
              <div className="ky-q-group-fields">
                <Select mode="multiple" className="ky-q-cell" value={majorCategories} onChange={setMajorCategories}
                        options={categoryOpts} allowClear showSearch optionFilterProp="label" maxTagCount="responsive"
                        placeholder="专业大类 / 门类（可多选）" />
                <Select mode="multiple" className="ky-q-cell" value={studyModes} onChange={setStudyModes}
                        options={studyModeOpts} allowClear maxTagCount="responsive" placeholder="培养方式（全日制/非全）" />
                <Select mode="multiple" className="ky-q-cell" value={durations} onChange={setDurations}
                        options={durationOpts} allowClear maxTagCount="responsive" placeholder="学制年制（可多选）" />
                <Select className="ky-q-cell" value={firstYearPreset} onChange={setFirstYearPreset}
                        options={[
                          { value: '2027-2027', label: '2027 新开专业（首次招录）' },
                          { value: '2026-2027', label: '2026–2027 首次招录' },
                          { value: '2025-2027', label: '2025–2027 首次招录' },
                          { value: '2024-2027', label: '2024 年以来首次招录' },
                        ]}
                        allowClear placeholder="首次招录 / 新开专业" />
              </div>
            </div>

            <div className="ky-q-adv-group">
              <div className="ky-q-group-title">分数与时间窗</div>
              <div className="ky-q-group-fields ky-q-group-ranges">
                <div className="ky-q-range-box ky-q-range-wide">
                  <Segmented size="small" value={scoreKind} onChange={setScoreKind}
                             options={[{ label: '总分', value: 'raw' }, { label: '超国家线', value: 'w' }]} />
                  <Input value={scoreMin} onChange={(e) => setScoreMin(e.target.value)}
                         onPressEnter={search} placeholder={scoreKind === 'w' ? '最低超线' : '最低分'} inputMode="numeric" />
                  <span className="ky-q-sep">–</span>
                  <Input value={scoreMax} onChange={(e) => setScoreMax(e.target.value)}
                         onPressEnter={search} placeholder={scoreKind === 'w' ? '最高超线' : '最高分'} inputMode="numeric" />
                </div>
                <div className="ky-q-range-box">
                  <span className="ky-q-label">学费</span>
                  <Input value={tuitionMin} onChange={(e) => setTuitionMin(e.target.value)}
                         onPressEnter={search} placeholder="最低(元/年)" inputMode="numeric" />
                  <span className="ky-q-sep">–</span>
                  <Input value={tuitionMax} onChange={(e) => setTuitionMax(e.target.value)}
                         onPressEnter={search} placeholder="最高(元/年)" inputMode="numeric" />
                </div>
                <div className="ky-q-range-box">
                  <span className="ky-q-label">年份</span>
                  <Input value={yearFrom} onChange={(e) => setYearFrom(e.target.value)}
                         onPressEnter={search} placeholder="起始年" inputMode="numeric" />
                  <span className="ky-q-sep">–</span>
                  <Input value={yearTo} onChange={(e) => setYearTo(e.target.value)}
                         onPressEnter={search} placeholder="结束年" inputMode="numeric" />
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>

      {activePills.length > 0 && (
        <div className="ky-q-active-pills">
          {activePills.map((p) => (
            <button key={p.key} type="button" className="ky-q-pill" onClick={p.clear} title="移除该条件">
              <span>{p.label}</span>
              <X size={11} className="ky-ic" />
            </button>
          ))}
        </div>
      )}

      <div className={`ky-q-compare-bar ${selectedRows.length >= 2 ? 'has-picks' : ''}`}>
        <div className="ky-hint" style={{ margin: 0 }}>
          {hint || (total ? `已加载 ${rows.length} / ${total} 条（${nSchools} 校）` : '支持不填校名直接按分数、地区、层级、专业大类、科目检索')}
        </div>
        <div className="ky-q-compare-actions">
          {(features.ui_changes_elig || features.ui_adjust_radar || features.forecast_api) && (
            <div className="ky-q-tools-group">
              {features.forecast_api && (
                <Button size="small" icon={<Flame size={13} className="ky-ic" />} onClick={() => setBoomBustOpen(true)}>
                  爆冷/爆热榜
                </Button>
              )}
              {features.ui_changes_elig && (
                <Button size="small" icon={<History size={13} className="ky-ic" />} onClick={() => setChangesOpen(true)}>
                  改考 / 资格
                </Button>
              )}
              {features.ui_adjust_radar && (
                <Button size="small" icon={<Compass size={13} className="ky-ic" />} onClick={() => setRadarOpen(true)}>
                  调剂雷达
                </Button>
              )}
            </div>
          )}
          <Button size="small" type={selectedRows.length >= 2 ? 'primary' : 'default'}
                  icon={<GitCompareArrows size={13} className="ky-ic" />} disabled={rows.length < 2} onClick={runDeepCompare}>
            {selectedRows.length >= 2 ? `深度对比已选 (${selectedRows.length})` : '深度对比当前前 10 条'}
          </Button>
          {onAskCompare && rows.length >= 2 && (
            <Button size="small" type="link" icon={<Sparkles size={13} className="ky-ic" />} onClick={sendCompareToChat}>
              转入对话分析 →
            </Button>
          )}
        </div>
      </div>

      {painPoints && (
        <div className="ky-pp-card">
          <div className="ky-pp-head">择校风险红绿灯</div>
          {(painPoints.admission?.metrics || []).slice(0, 6).map((m, i) => {
            const lvl = m.traffic_light?.level || 'none'
            const ratioTxt = m.traffic_light
              ? `复录比 ${m.traffic_light.ratio}`
              : `复录比 ${m.retest_ratio != null ? m.retest_ratio : '—'}${m.value_status ? `（${m.value_status}）` : ''}`
            return (
              <div key={`${m.major_code}-${m.year}-${i}`} className="ky-pp-row">
                <span className="ky-pp-code">{m.major_code}</span>
                {m.year ? <span className="ky-pp-meta">{m.year}年</span> : null}
                <span className="ky-pp-light" data-light={lvl}>
                  <span className="ky-pp-dot" aria-hidden="true" />
                  <span>{ratioTxt}</span>
                </span>
                {m.avg_over_line != null && <span className="ky-pp-stat">复试均分超线 {m.avg_over_line}</span>}
                {m.line_trust && <span className="ky-pp-meta">{m.line_trust}</span>}
                {m.value_status && m.value_status !== 'observed' && (
                  <span className="ky-pp-status">{m.value_status}</span>
                )}
              </div>
            )
          })}
          {(painPoints.plan_2027?.quotas || []).slice(0, 3).map((q, i) => (
            <div key={`pp-plan-${i}`} className="ky-pp-plan">
              2027 统考净名额 {q.unified_exam_quota ?? '—'}
              {q.exempt_ratio != null ? `，推免占比 ${(q.exempt_ratio * 100).toFixed(1)}%` : (q.note ? `，${q.note}` : '')}
            </div>
          ))}
          {painPoints.plan_2027?.note && !(painPoints.plan_2027?.quotas || []).length && (
            <div className="ky-pp-meta" style={{ marginBottom: 4 }}>{painPoints.plan_2027.note}</div>
          )}
          <div className="ky-pp-foot">
            <span className="ky-pp-badge">一志愿/调剂：未采集</span>
            <span className="ky-pp-note">数值带 value_status 标注；库内未采集项不出数字</span>
          </div>
        </div>
      )}

      <Table className="ky-qtable" rowKey={rowKeyFn} columns={cols} dataSource={rows}
             loading={busy} size="small" tableLayout={isMobile ? 'auto' : 'fixed'}
             rowSelection={{
               selectedRowKeys: selectedKeys,
               onChange: (keys, picked) => { setSelectedKeys(keys); setSelectedRows(picked) },
             }}
             pagination={{
               defaultPageSize: 15, showSizeChanger: true,
               pageSizeOptions: [15, 30, 50, 100],
             }}
             scroll={isMobile ? { x: 680 } : undefined} />

      <Modal open={compareOpen} onCancel={() => setCompareOpen(false)} footer={null}
             title="深度对比（按考试科目口径分组）" width={880}>
        {compareBusy ? <div className="ky-hint">正在按 11408 / 22408 / 自命题分组对比…</div> : null}
        {compareData?.error ? <Alert type="error" message={compareData.error} /> : null}
        {compareData && !compareBusy && !compareData.error && (
          <Suspense fallback={<div className="ky-hint">加载对比视图…</div>}>
            <CompareMatrix
              compareData={compareData}
              shareEnabled={!!features.ui_compare_share}
              forecastsByKey={forecastsByKey}
              onAskCompare={onAskCompare ? sendCompareToChat : undefined}
            />
          </Suspense>
        )}
      </Modal>

      <Suspense fallback={null}>
        {simOpen && (
          <ScoreSimulator
            open={simOpen}
            onClose={() => setSimOpen(false)}
            record={simRecord}
            forecastEnabled={!!features.forecast_api}
          />
        )}
        {changesOpen && (
          <SubjectChangeTimeline
            open={changesOpen}
            onClose={() => setChangesOpen(false)}
            school={schools[0] || ''}
            majorCode={major || ''}
          />
        )}
        {radarOpen && (
          <AdjustRadar
            open={radarOpen}
            onClose={() => setRadarOpen(false)}
            school={schools[0] || ''}
            majorCode={major || ''}
          />
        )}
        {boomBustOpen && (
          <BoomBustRadar
            open={boomBustOpen}
            onClose={() => setBoomBustOpen(false)}
            onSimulate={(rec) => { setBoomBustOpen(false); setSimRecord(rec); setSimOpen(true) }}
          />
        )}
      </Suspense>
    </div>
  )
}
