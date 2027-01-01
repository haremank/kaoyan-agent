// 纯 JS 图表元信息派生与 ECharts option 构建器（供 Chart.jsx 消费与单元测试）
// R57：判断引擎 10 因子中文映射与权重常量（对齐 engine.py L_WEIGHTS / B_WEIGHTS）
const FACTOR_META = {
  L1: { label: 'L1 低水位', group: 'L', weight: 25 },
  L2: { label: 'L2 大样本池', group: 'L', weight: 20 },
  L3: { label: 'L3 改考408窗口', group: 'L', weight: 20 },
  L4: { label: 'L4 信息低传播', group: 'L', weight: 20 },
  L5: { label: 'L5 名额充裕', group: 'L', weight: 15 },
  B1: { label: 'B1 低分扩招拥挤', group: 'B', weight: 30 },
  B2: { label: 'B2 远超同层中位', group: 'B', weight: 15 },
  B3: { label: 'B3 上年爆冷回调', group: 'B', weight: 10 },
  B4: { label: 'B4 洼地高传播', group: 'B', weight: 20 },
  B5: { label: 'B5 报考激增', group: 'B', weight: 25 },
}

// 多系列同校内按专业下标分配线型与拐点形状（WCAG 非仅靠颜色区分）
const STYLE_VARIANTS = [
  { lineType: 'solid', symbol: 'circle' },
  { lineType: 'dashed', symbol: 'emptyCircle' },
  { lineType: 'dotted', symbol: 'rect' },
  { lineType: 'dashed', symbol: 'triangle' },
]

const LIGHT_DEFAULTS = {
  c1: '#2563EB',
  c2: '#E11D48',
  c3: '#059669',
  c4: '#D97706',
  c5: '#7C3AED',
  c6: '#0D9488',
  // R58c：色板扩到 10 色——42 校对比可到 8+ 所院校，6 色取模会让第 7/8 校
  // 与第 1/2 校同色同线型（各自首个专业都是实线），画布上彻底无法区分。
  // R58E（T3-2/agy R8）：c7/c8 经 CIEDE2000 + 白底 WCAG 对比度（≥3.0）双重
  // 筛选——#FACC15 距离达标但对比度仅 1.53:1（浅底近隐形），换青-700。
  c7: '#0E7490',
  c8: '#92400E',
  c9: '#65A30D',
  c10: '#0EA5E9',
  nat: '#64748B',
  grid: '#E2E8F0',
  axis: '#64748B',
  tooltipBg: 'rgba(255, 255, 255, 0.96)',
  text: '#0F172A',
  border: '#E2E8F0',
  up: '#DC2626',
  upBg: 'rgba(220, 38, 38, 0.08)',
  down: '#059669',
  downBg: 'rgba(5, 150, 105, 0.08)',
  mono: '"SFMono-Regular", ui-monospace, Consolas, "Liberation Mono", Menlo, Courier, monospace',
}

const DARK_DEFAULTS = {
  c1: '#3B82F6',
  c2: '#FB7185',
  c3: '#34D399',
  c4: '#FBBF24',
  c5: '#A78BFA',
  c6: '#2DD4BF',
  c7: '#F97316',
  c8: '#E2E8F0',
  c9: '#A3E635',
  c10: '#38BDF8',
  nat: '#94A3B8',
  grid: '#1E293B',
  axis: '#94A3B8',
  tooltipBg: 'rgba(17, 24, 39, 0.95)',
  text: '#F1F5F9',
  border: '#1E293B',
  up: '#F87171',
  upBg: 'rgba(248, 113, 113, 0.14)',
  down: '#34D399',
  downBg: 'rgba(52, 211, 153, 0.14)',
  mono: '"SFMono-Regular", ui-monospace, Consolas, "Liberation Mono", Menlo, Courier, monospace',
}

function round1(n) {
  return Math.round(Number(n) * 10) / 10
}

function fmtSigned(d, unit = '分') {
  if (d == null || Number.isNaN(Number(d))) return '—'
  const v = round1(d)
  if (v > 0) return `+${v}${unit}`
  if (v < 0) return `${v}${unit}`
  return `0${unit}`
}

function trendOf(d) {
  if (d == null || Number.isNaN(Number(d))) return 'flat'
  if (d > 0) return 'up'
  if (d < 0) return 'down'
  return 'flat'
}

function escHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

function withAlpha(color, alpha) {
  const c = String(color || '').trim()
  if (c.startsWith('#')) {
    const hex = c.slice(1)
    const full = hex.length === 3
      ? hex.split('').map((ch) => ch + ch).join('')
      : hex
    if (full.length === 6) {
      const r = parseInt(full.slice(0, 2), 16)
      const g = parseInt(full.slice(2, 4), 16)
      const b = parseInt(full.slice(4, 6), 16)
      return `rgba(${r}, ${g}, ${b}, ${alpha})`
    }
  }
  const m = c.match(/rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/i)
  if (m) return `rgba(${m[1]}, ${m[2]}, ${m[3]}, ${alpha})`
  return c
}

// S3 移动端：各 chartOption 分支共用的三处默认值。均为「已有键则保留」的 merge，不覆盖分支自定值。
// tooltip.confine：窄屏上 tooltip 被画布裁切是 375px 的真实缺陷。
function withTooltipDefault(tooltip) {
  if (!tooltip || typeof tooltip !== 'object') return tooltip
  return { confine: true, ...tooltip }
}
// legend.type='scroll'：系列多时在窄屏换行/挤压绘图区；scroll 让图例单行翻页。
function withLegendDefault(legend) {
  if (!legend || typeof legend !== 'object') return legend
  return { type: 'scroll', ...legend }
}
// grid 左右边距在移动端收窄；containLabel 让轴标签自行占位，不用手算 margin。
function mobileGrid(top, bottom, extra = {}) {
  return { left: 8, right: 8, top, bottom, containLabel: true, ...extra }
}

function readChartTokens(dark = false) {
  const isDark = Boolean(dark)
  const fb = isDark ? DARK_DEFAULTS : LIGHT_DEFAULTS
  if (typeof window === 'undefined' || typeof document === 'undefined' || !window.getComputedStyle) {
    return { ...fb, palette: [fb.c1, fb.c2, fb.c3, fb.c4, fb.c5, fb.c6, fb.c7, fb.c8, fb.c9, fb.c10] }
  }
  const root = document.documentElement
  const domThemeDark = root?.dataset?.theme === 'dark'
  // 若入参 dark 与当前 DOM data-theme 同步，优先读取 CSS 变量；若正处于切换帧，用对应分支缺省值兜底
  const style = domThemeDark === isDark ? window.getComputedStyle(root) : null
  const get = (name, fallback) => {
    if (!style) return fallback
    const v = style.getPropertyValue(name)?.trim()
    return v || fallback
  }
  const c1 = get('--ky-chart-1', fb.c1)
  const c2 = get('--ky-chart-2', fb.c2)
  const c3 = get('--ky-chart-3', fb.c3)
  const c4 = get('--ky-chart-4', fb.c4)
  const c5 = get('--ky-chart-5', fb.c5)
  const c6 = get('--ky-chart-6', fb.c6)
  // R58c：--ky-chart-7..10 缺失（旧 CSS/分享页无 token）时用 JS 缺省值兜底
  const c7 = get('--ky-chart-7', fb.c7)
  const c8 = get('--ky-chart-8', fb.c8)
  const c9 = get('--ky-chart-9', fb.c9)
  const c10 = get('--ky-chart-10', fb.c10)
  return {
    c1,
    c2,
    c3,
    c4,
    c5,
    c6,
    c7,
    c8,
    c9,
    c10,
    palette: [c1, c2, c3, c4, c5, c6, c7, c8, c9, c10],
    nat: get('--ky-chart-nat', fb.nat),
    grid: get('--ky-chart-grid', fb.grid),
    axis: get('--ky-chart-axis', fb.axis),
    tooltipBg: get('--ky-chart-tooltip-bg', fb.tooltipBg),
    text: get('--ky-text', fb.text),
    border: get('--ky-border', fb.border),
    up: get('--ky-up-text', fb.up),
    upBg: get('--ky-up-bg', fb.upBg),
    down: get('--ky-down-text', fb.down),
    downBg: get('--ky-down-bg', fb.downBg),
    mono: get('--ky-font-mono', fb.mono),
  }
}

function normalizeLineSeries(c) {
  // R58c：bar（单年多序列对比）数据形状与 line 相同，走同一归一化
  if (!c || (c.type !== 'line' && c.type !== 'bar') || !Array.isArray(c.series)) return []
  return c.series
    .map((s) => {
      const pts = Array.isArray(s?.points)
        ? s.points
            .filter((p) => p && p.year != null && p.value != null && Number.isFinite(Number(p.value)))
            .map((p) => ({ ...p, year: p.year, value: round1(p.value) }))
            .sort((a, b) => Number(a.year) - Number(b.year))
        : []
      return {
        ...s,
        name: String(s?.name || '未命名序列'),
        points: pts,
      }
    })
    .filter((s) => s.points.length > 0)
}

function extractSchoolKey(s, chartSchool = null) {
  if (s?.school) return String(s.school)
  const nm = String(s?.name || '')
  if (nm.includes(' ')) return nm.slice(0, nm.lastIndexOf(' '))
  return chartSchool ? String(chartSchool) : nm
}

function displaySeriesName(s) {
  const nm = String(s?.name || '')
  const mj = String(s?.major_name || '').trim()
  if (mj && !nm.includes(mj)) return `${nm} ${mj}`
  return nm
}

// R57b（独立审核 A7）：图表 payload 只有 year/value；从同消息 citations
// （year/major_code/values=[yuanxian, score_w, natline]）反查补 natline 与差额 W。
// R57b2（复审 NEW-1）：只认面板引用（排除 web=on 追加的【网】摘要值），并且必须
// 年份 + 原值 + 专业码同时匹配；不再按年份兜底，避免跨专业/跨校把别校国家线安上来。
function _majorFromName(name) {
  const m = String(name || '').match(/(\d{6}|\d{4}Z\d{1,2}|\d{4})\s*$/)
  return m ? m[1] : null
}

export function enrichChart(c, citations) {
  if (!c || c.type !== 'line' || !Array.isArray(c.series) ||
      !Array.isArray(citations) || citations.length === 0) return c
  const panelCites = citations.filter((cit) =>
    cit && cit.year != null && cit.grade !== '【网】' &&
    Array.isArray(cit.values) && cit.values.length >= 2 &&
    Number.isFinite(Number(cit.values[0])))
  if (panelCites.length === 0) return c
  return {
    ...c,
    series: c.series.map((s) => {
      const maj = _majorFromName(s?.name)
      return {
        ...s,
        points: (s.points || []).map((p) => {
          if (p?.source_label) return p
          const pv = Number(p?.value)
          const hit = panelCites.find((cit) =>
            Number(cit.year) === Number(p?.year) &&
            Math.abs(Number(cit.values[0]) - pv) < 0.5 &&
            (!maj || !cit.major_code || String(cit.major_code) === maj))
          if (!hit) return p
          return {
            ...p,
            natline: p.natline ?? (hit.values.length >= 3 ? hit.values[2] : null),
            w: p.w ?? (hit.values.length >= 2 ? hit.values[1] : null),
          }
        }),
      }
    }),
  }
}

export function deriveChartMeta(c) {
  if (!c || typeof c !== 'object') return null

  if (c.type === 'line' || c.type === 'bar') {
    const validSeries = normalizeLineSeries(c)
    if (validSeries.length === 0) return null

    const years = [...new Set(validSeries.flatMap((s) => s.points.map((p) => p.year)))].sort(
      (a, b) => Number(a) - Number(b)
    )
    if (years.length === 0) return null
    const y0 = years[0]
    const y1 = years[years.length - 1]
    const includesHistory = c.source === 'panel_and_history'
    const badgeSource = c.source === 'engine' ? 'engine' : 'panel'
    const badgeLabel = includesHistory ? '库内与历史来源' : (badgeSource === 'panel' ? '核验面板' : '判断引擎')
    const hasDerived = validSeries.some((s) => s.points.some((p) => p.derived))

    if (validSeries.length === 1) {
      const s = validSeries[0]
      const pts = s.points
      const latestPt = pts[pts.length - 1]
      const prevPt = pts.length >= 2 ? pts[pts.length - 2] : null
      // R57b（独立审核 A4）：只有相邻年份才叫“同比/较上年”；断档年份直接标年份差，
      // 避免把 2024→2026 说成“较上年”。
      const prevConsecutive = prevPt != null &&
        Number(latestPt.year) - Number(prevPt.year) === 1
      const latest = latestPt.value
      const delta = prevPt ? round1(latest - prevPt.value) : null
      const avg = round1(pts.reduce((acc, p) => acc + p.value, 0) / pts.length)
      const maxPt = pts.reduce((a, b) => (b.value >= a.value ? b : a), pts[0])
      const minPt = pts.reduce((a, b) => (b.value <= a.value ? b : a), pts[0])

      const hasSchoolInName = s.name.includes(' ') || Boolean(c.school)
      const fullLabel = c.school && !s.name.startsWith(c.school) ? `${c.school} ${s.name}` : s.name
      const heading = hasSchoolInName
        ? `${fullLabel} 近 ${pts.length} 年院线走势`
        : `${fullLabel} 院线走势（${y0}–${y1}）`

      const deltaClause = delta != null
        ? `（较${prevConsecutive ? '上年' : ` ${prevPt.year} 年`} ${fmtSigned(delta, ' 分')}）`
        : ''
      const sub = `最新 ${latestPt.year} 年 ${latest} 分${deltaClause}，历年均值 ${avg} 分`

      const kpis = [
        {
          label: `最新 (${latestPt.year})`,
          val: `${latest}分`,
          delta: delta != null ? fmtSigned(delta, '分') : '首年观测',
          trend: trendOf(delta),
        },
        {
          label: prevConsecutive ? '同比变化' : '较上年份',
          val: delta != null ? fmtSigned(delta, '分') : '—',
          delta: prevPt
            ? `${prevConsecutive ? '上年' : `${prevPt.year} 年`} ${prevPt.value}分`
            : '无上年基数',
          trend: trendOf(delta),
        },
        {
          label: '峰 / 谷值',
          val: `${maxPt.value} / ${minPt.value}分`,
          delta: `${maxPt.year} / ${minPt.year}年`,
          trend: 'flat',
        },
        {
          label: '历年均值',
          val: `${avg}分`,
          delta:
            latestPt.natline != null
              ? `超国家线 +${round1(latest - latestPt.natline)}分`
              : latestPt.w != null
                ? `超国家线 +${latestPt.w}分`
                : `${y0}–${y1} (${pts.length}年)`,
          trend: 'flat',
        },
      ]

      const tableHeaders = [
        { key: 'year', label: '年份', num: false },
        { key: 'val_0', label: `${s.name} (分)`, num: true },
        { key: 'delta_0', label: '较上年变化', num: true },
      ]
      const tableRows = years.map((y, yi) => {
        const pt = pts.find((p) => p.year === y)
        const prevYear = yi > 0 ? years[yi - 1] : null
        const prev = prevYear != null ? pts.find((p) => p.year === prevYear) : null
        // R57b（A4）：跨年份断档时不把两年差说成“较上年变化”。
        const d = pt && prev && Number(y) - Number(prevYear) === 1
          ? round1(pt.value - prev.value) : null
        return {
          year: y,
          cells: [
            {
              text: pt ? `${pt.value} 分` : '—',
              derived: Boolean(pt?.derived),
              num: true,
            },
            {
              text: d != null ? fmtSigned(d, ' 分') : '—',
              trend: trendOf(d),
              num: true,
            },
          ],
        }
      })

      const ariaSummary = `${heading}。${sub}，峰值 ${maxPt.year} 年 ${maxPt.value} 分，谷值 ${minPt.year} 年 ${minPt.value} 分。`
      return {
        heading,
        sub,
        badgeLabel,
        badgeSource,
        kpis,
        tableHeaders,
        tableRows,
        footLeft: hasDerived
          ? '● 实心点：院线 · ○ 空心点：校线/资格线'
          : '● 实线拐点：历年复试院线',
        footRight: `年份跨度 ${y0}–${y1} · 单位：总分(分)`,
        ariaSummary,
      }
    }

    // 多系列折线 / 柱状对比
    const schools = [...new Set(validSeries.map((s) => extractSchoolKey(s, c.school)))]
    // R57b2（复审 A4）：优先找“所有序列都有”的最近年份做同年对比；不存在共同年时
    // 退回各序列末点，并在名称后标注各自年份，避免 gap=0 / 拿旧年份冒充同年。
    const commonYear = [...years].reverse().find((y) =>
      validSeries.every((s) => s.points.some((p) => Number(p.year) === Number(y))))
    const sameYear = commonYear != null
    let latestItems = validSeries
      .map((s) => {
        const pt = sameYear
          ? s.points.find((p) => Number(p.year) === Number(commonYear))
          : s.points[s.points.length - 1]
        const label = displaySeriesName(s)
        return pt
          ? { name: sameYear ? label : `${label}（${pt.year}）`, value: pt.value, year: pt.year }
          : null
      })
      .filter(Boolean)
    latestItems = latestItems.sort((a, b) => b.value - a.value)

    const maxItem = latestItems[0] || { name: displaySeriesName(validSeries[0]), value: 0 }
    const minItem = latestItems[latestItems.length - 1] || maxItem
    const gap = round1(maxItem.value - minItem.value)
    const compareLabel = sameYear ? `${commonYear} 年` : '各序列最新年'

    const isBar = c.type === 'bar'
    // R58c：bar 是单年对比视图，标题写单年而不是「2021–2026」年份跨度
    const spanLabel = isBar && y0 === y1 ? `${y1} 年` : `${y0}–${y1}`
    const heading = includesHistory
      ? `${c.school ? `${c.school} ` : ''}历年复试线对照（${spanLabel}）`
      : schools.length > 1
      ? `${schools.length} 所院校院线对比（${spanLabel}）`
      : `${c.school ? `${c.school} ` : ''}${validSeries.length} 个专业院线对比（${spanLabel}）`
    const sub = includesHistory
      ? '按当年招生代码对照，可查看历史分数的来源。'
      : `${compareLabel}最高 ${maxItem.name} ${maxItem.value} 分，最低 ${minItem.name} ${minItem.value} 分（极差 ${gap} 分）`

    const kpis = [
      {
        label: '对比序列',
        val: `${validSeries.length} 条`,
        delta: schools.length > 1 ? `${schools.length} 所院校` : '同校多专业',
        trend: 'flat',
      },
      {
        label: `${compareLabel}最高`,
        val: `${maxItem.value}分`,
        delta: maxItem.name,
        trend: 'up',
      },
      {
        label: `${compareLabel}最低`,
        val: `${minItem.value}分`,
        delta: minItem.name,
        trend: 'down',
      },
      {
        label: '历年跨度',
        val: `${y0}–${y1}`,
        delta: `极差 ${gap}分`,
        trend: 'flat',
      },
    ]

    const tableHeaders = [
      { key: 'year', label: '年份', num: false },
      ...validSeries.flatMap((s, si) => [
        { key: `val_${si}`, label: `${s.name} (分)`, num: true },
        { key: `delta_${si}`, label: `${s.name} 同比`, num: true },
      ]),
    ]
    const tableRows = years.map((y, yi) => {
      const prevY = yi > 0 ? years[yi - 1] : null
      const cells = validSeries.flatMap((s) => {
        const pt = s.points.find((p) => p.year === y)
        const prev = prevY != null ? s.points.find((p) => p.year === prevY) : null
        const d = pt && prev && Number(y) - Number(prevY) === 1
          ? round1(pt.value - prev.value) : null
        return [
          {
            text: pt ? `${pt.value} 分${pt.source_label ? ` · ${pt.source_label}` : ''}` : '—',
            derived: Boolean(pt?.derived),
            num: true,
          },
          {
            text: d != null ? fmtSigned(d, ' 分') : '—',
            trend: trendOf(d),
            num: true,
          },
        ]
      })
      return { year: y, cells }
    })

    const ariaSummary = `${heading}。${sub}。共包含 ${validSeries.map((s) => s.name).join('、')} 等序列。`
    return {
      heading,
      sub,
      badgeLabel,
      badgeSource,
      kpis: includesHistory ? [] : kpis,
      tableHeaders,
      tableRows,
      footLeft: isBar
        ? `${schools.length > 1 ? '同校同色 · ' : ''}柱顶标分 · 纵轴已聚焦分差区间（非零起点）`
        : includesHistory ? '线型与标记区分各年招生代码' : '同校同色 · 实线●/虚线○/点线■ 区分同校不同专业序列',
      footRight: `年份跨度 ${y0}–${y1} · 悬停序列可聚焦高亮`,
      ariaSummary,
    }
  }

  if (c.type === 'radar') {
    if (!Array.isArray(c.indicators) || c.indicators.length === 0 || !Array.isArray(c.value) || c.value.length === 0) {
      return null
    }
    const items = c.indicators.map((ind, idx) => {
      const key = String(ind?.name || `F${idx + 1}`)
      const fm = FACTOR_META[key] || {
        label: key,
        group: key.startsWith('B') ? 'B' : 'L',
        weight: 15,
      }
      const val = Number.isFinite(Number(c.value[idx])) ? round1(c.value[idx]) : 0
      return { key, label: fm.label, group: fm.group, weight: fm.weight, max: ind?.max ?? 1, val }
    })

    const lItems = items.filter((it) => it.group === 'L')
    const bItems = items.filter((it) => it.group === 'B')
    const lHits = lItems.filter((it) => it.val > 0).length
    const bHits = bItems.filter((it) => it.val > 0).length
    const rawL = lItems.reduce((acc, it) => acc + it.val * it.weight, 0)
    const bScore = round1(bItems.reduce((acc, it) => acc + it.val * it.weight, 0))
    const b4 = items.find((it) => it.key === 'B4')?.val || 0
    const lScore = round1(b4 === 1 ? rawL * 0.5 : rawL)
    // R57b（独立审核 A1）：charts.py 不输出 card，前端无权按阈值伪造「综合判定」——
    // engine.py 还有小池不可识别、事件年直通、结构性贴线 L 封顶 30 等前置规则，
    // 前端阈值推算会与同条回答正文结论矛盾。没有 card 时只展示客观命中/原始加权。
    const engineClass = c.card?.class || null

    const schoolPrefix = c.school ? `${c.school} ` : ''
    const heading = `${schoolPrefix}择校判断因子画像（L 利好 vs B 风险）`
    const sub = `捡漏利好命中 ${lHits}/${lItems.length || 5} 项 · 风险信号命中 ${bHits}/${bItems.length || 5} 项（值域 0–1）`
    const badgeSource = c.source === 'panel' ? 'panel' : 'engine'
    const badgeLabel = badgeSource === 'engine' ? '判断引擎' : '核验面板'

    const kpis = [
      engineClass
        ? {
            label: '综合判定',
            val: engineClass,
            delta: '引擎判定',
            trend: engineClass === '避让' ? 'up' : engineClass === '捡漏候选' ? 'down' : 'flat',
          }
        : {
            label: '信号命中',
            val: `${lHits + bHits} / ${items.length}`,
            delta: `利好 L${lHits} · 风险 B${bHits}`,
            trend: 'flat',
          },
      {
        label: '利好原始加权(L)',
        val: `${lScore}分`,
        delta: `命中 ${lHits}/${lItems.length || 5} 项 · 未套引擎阈值`,
        trend: lScore >= 40 ? 'down' : 'flat',
      },
      {
        label: '风险原始加权(B)',
        val: `${bScore}分`,
        delta: `命中 ${bHits}/${bItems.length || 5} 项`,
        trend: bScore >= 30 ? 'up' : 'flat',
      },
      {
        label: '评估维度',
        val: `${items.length} 项`,
        delta: 'L1–L5 / B1–B5',
        trend: 'flat',
      },
    ]

    const tableHeaders = [
      { key: 'factor', label: '判断因子维度', num: false },
      { key: 'group', label: '因子方向', num: false },
      { key: 'val', label: '因子得分 (0–1)', num: true },
      { key: 'delta', label: '较基准状态', num: true },
    ]
    const tableRows = items.map((it) => ({
      year: it.label,
      cells: [
        {
          text: it.group === 'L' ? '捡漏利好 (L)' : '风险信号 (B)',
          num: false,
        },
        {
          text: `${it.val}`,
          num: true,
        },
        {
          text: it.val >= 1 ? `满分触发 (+${it.weight}权)` : it.val > 0 ? `半幅触发 (+${round1(it.val * it.weight)}权)` : '未触发 (0)',
          trend: it.val > 0 ? (it.group === 'B' ? 'up' : 'down') : 'flat',
          num: true,
        },
      ],
    }))

    const ariaSummary = `${heading}。${sub}，利好原始加权 ${lScore} 分，风险原始加权 ${bScore} 分。` +
      (engineClass ? `引擎判定：${engineClass}。` : '图表不代替引擎阈值判定。')
    return {
      heading,
      sub,
      badgeLabel,
      badgeSource,
      kpis,
      tableHeaders,
      tableRows,
      footLeft: '● 翠绿实线层：捡漏利好因子 (L1–L5) · ┄ 琥珀虚线层：爆冷/拥挤风险因子 (B1–B5)',
      footRight: '值域 0（未触发）/ 0.5（半幅）/ 1（显著命中）',
      ariaSummary,
    }
  }

  // F-05：通用类目柱状图（与院线 year-bar 彻底解耦，支持横/纵、零基线、任意单位）
  if (c.type === 'category_bar') {
    const cats = Array.isArray(c.categories) ? c.categories.map((x) => String(x)) : []
    const s0 = Array.isArray(c.series) && c.series[0] ? c.series[0] : null
    const rawVals = Array.isArray(s0?.values) ? s0.values : []
    const pairs = cats
      .map((label, idx) => ({
        label,
        value: Number(rawVals[idx]),
        meta: Array.isArray(c.items_meta) ? c.items_meta[idx] : null,
      }))
      .filter((x) => x.label && Number.isFinite(x.value))
    if (!pairs.length) return null

    const unit = String(c.unit || '')
    const isHoriz = c.orientation !== 'vertical'
    const topItem = pairs.reduce((a, b) => (b.value >= a.value ? b : a), pairs[0])
    const sumVal = round1(pairs.reduce((acc, x) => acc + x.value, 0))
    const avgVal = round1(sumVal / pairs.length)
    const badgeSource = c.source === 'engine' ? 'engine' : 'panel'
    const badgeLabel = badgeSource === 'engine' ? '智能引擎' : '核验统计'
    const heading = String(c.title || '分布统计图')
    const sub = String(c.subtitle || `共 ${pairs.length} 项 · 最高 ${topItem.label}（${topItem.value}${unit}）`)
    const kpis = [
      { label: '最高项', val: `${topItem.value}${unit}`, delta: topItem.label.slice(0, 12), trend: 'flat' },
      { label: '均值', val: `${avgVal}${unit}`, delta: `${pairs.length} 项统计`, trend: 'flat' },
      { label: '入围条目', val: `${pairs.length} 项`, delta: badgeLabel, trend: 'flat' },
    ]
    const tableHeaders = [
      { key: 'label', label: '类目', num: false },
      { key: 'val', label: `${s0?.name || '数值'}${unit ? ` (${unit})` : ''}`, num: true },
    ]
    const tableRows = pairs.map((x) => ({
      label: x.label,
      year: x.label,
      cells: [{ text: `${round1(x.value)} ${unit}`.trim(), num: true }],
    }))
    const preferredHeight = isHoriz ? Math.min(440, Math.max(260, pairs.length * 34 + 68)) : 280
    return {
      heading,
      sub,
      badgeLabel,
      badgeSource,
      kpis,
      tableHeaders,
      tableRows,
      preferredHeight,
      footLeft: c.zero_baseline !== false ? '零基线柱图 · 长度严格按真实数值等比例映射' : '紧凑比例对比',
      footRight: s0?.name ? `指标：${s0.name}` : '确定性统计载荷',
      ariaSummary: `${heading}。${sub}。`,
    }
  }

  // 宏观占比环形图
  if (c.type === 'pie') {
    const slices = Array.isArray(c.slices)
      ? c.slices.filter((s) => s?.name && Number.isFinite(Number(s.value)) && Number(s.value) > 0)
      : []
    if (!slices.length) return null
    const total = slices.reduce((acc, s) => acc + Number(s.value), 0)
    if (total <= 0) return null
    const unit = String(c.unit || '')
    const top = slices.reduce((a, b) => (Number(b.value) >= Number(a.value) ? b : a), slices[0])
    const heading = String(c.title || '结构占比分布')
    const sub = String(c.subtitle || `共 ${round1(total)}${unit} · 占比最高：${top.name}`)
    const badgeSource = c.source === 'engine' ? 'engine' : 'panel'
    const badgeLabel = badgeSource === 'engine' ? '智能引擎' : '宏观统计'
    const kpis = Array.isArray(c.kpis) && c.kpis.length
      ? c.kpis
      : slices.slice(0, 4).map((s) => ({
          label: String(s.name),
          val: `${round1((Number(s.value) / total) * 100)}%`,
          delta: `${s.value}${unit}`,
          trend: 'flat',
        }))
    const tableHeaders = [
      { key: 'label', label: '分类', num: false },
      { key: 'val', label: `数量${unit ? ` (${unit})` : ''}`, num: true },
      { key: 'pct', label: '占比', num: true },
    ]
    const tableRows = slices.map((s) => {
      const pct = round1((Number(s.value) / total) * 100)
      return {
        label: String(s.name),
        year: String(s.name),
        cells: [
          { text: `${s.value} ${unit}`.trim(), num: true },
          { text: `${pct}%`, num: true },
        ],
      }
    })
    return {
      heading,
      sub,
      badgeLabel,
      badgeSource,
      kpis,
      tableHeaders,
      tableRows,
      preferredHeight: 300,
      footLeft: '环形占比视图 · 数值均经去重统计',
      footRight: `总样本：${round1(total)}${unit}`,
      ariaSummary: `${heading}。${sub}。`,
    }
  }

  // F-10：MCDA 冲稳保象限散点气泡图
  if (c.type === 'scatter') {
    const pts = Array.isArray(c.points)
      ? c.points.filter((p) => p && Number.isFinite(Number(p.delta)) && Number.isFinite(Number(p.score)))
      : []
    if (!pts.length) return null
    const counts = { 冲: 0, 稳: 0, 保: 0 }
    pts.forEach((p) => { if (counts[p.bucket] !== undefined) counts[p.bucket] += 1 })
    const top = pts.reduce((a, b) => (Number(b.score) >= Number(a.score) ? b : a), pts[0])
    const heading = String(c.title || 'MCDA 冲稳保象限图')
    const sub = String(c.subtitle || `已入围 ${pts.length} 所推荐院校`)
    const kpis = [
      { label: '最高 MCDA', val: `${top.score}分`, delta: `${top.school} (${top.bucket})`, trend: 'flat' },
      { label: '冲刺候选', val: `${counts['冲']} 所`, delta: 'Δ∈[-15,+5)', trend: 'up' },
      { label: '稳妥候选', val: `${counts['稳']} 所`, delta: 'Δ∈[+5,+20)', trend: 'flat' },
      { label: '保底候选', val: `${counts['保']} 所`, delta: 'Δ≥+20', trend: 'down' },
    ]
    const tableHeaders = [
      { key: 'label', label: '院校 / 专业', num: false },
      { key: 'bucket', label: '档位', num: false },
      { key: 'delta', label: '预估分差', num: true },
      { key: 'score', label: 'MCDA', num: true },
      { key: 'quota', label: '名额', num: true },
    ]
    const tableRows = pts.map((p) => ({
      label: `${p.school} ${p.major_code || ''}`.trim(),
      year: String(p.school),
      cells: [
        { text: p.bucket || '—', num: false },
        { text: fmtSigned(p.delta, '分'), trend: Number(p.delta) >= 5 ? 'down' : 'up', num: true },
        { text: `${p.score}`, num: true },
        { text: p.quota != null ? `${p.quota}` : '未公布', num: true },
      ],
    }))
    return {
      heading,
      sub,
      badgeLabel: 'MCDA 引擎',
      badgeSource: 'engine',
      kpis,
      tableHeaders,
      tableRows,
      preferredHeight: 320,
      footLeft: '虚线空心圆表示官方名额暂未公布 · 边界阈值来自后端 MCDA 规则',
      footRight: '悬停气泡查看院线中位与复录比',
      ariaSummary: `${heading}。${sub}。`,
    }
  }

  // F-09：Conformal 历史线 + q10~q90 预测置信带
  if (c.type === 'forecast_band') {
    const t = c.target
    if (!t || !Number.isFinite(Number(t.q10)) || !Number.isFinite(Number(t.q50)) || !Number.isFinite(Number(t.q90))) {
      return null
    }
    const hist = Array.isArray(c.history)
      ? c.history
          .filter((h) => h && h.year != null && Number.isFinite(Number(h.value)))
          .map((h) => ({ year: Number(h.year), value: round1(h.value) }))
          .sort((a, b) => a.year - b.year)
      : []
    const q25Num = Number.isFinite(Number(t.q25))
      ? round1(t.q25)
      : round1(Number(t.q50) - 0.5263 * (Number(t.q50) - Number(t.q10)))
    const q75Num = Number.isFinite(Number(t.q75))
      ? round1(t.q75)
      : round1(Number(t.q50) + 0.5263 * (Number(t.q90) - Number(t.q50)))
    // 缺年断轴检测（如 2019→2022 缺 2020–2021）
    const gaps = []
    for (let i = 1; i < hist.length; i += 1) {
      if (hist[i].year - hist[i - 1].year > 1) {
        const gStart = hist[i - 1].year + 1
        const gEnd = hist[i].year - 1
        gaps.push(gStart === gEnd ? `${gStart}` : `${gStart}–${gEnd}`)
      }
    }
    const gapNote = gaps.length ? `（缺 ${gaps.join('、')}）` : ''
    const heading = String(c.title || `${c.school || ''} ${t.year} 分数线预测置信带`.trim())
    const sigPart = t.qualitative_signal ? ` · ${t.qualitative_signal}` : ''
    const coreLabel = t.exact_core_band ? '校准核心50%' : '核心50%'
    const sub = `${coreLabel}带 [${q25Num}, ${q75Num}] 分 · 80%警戒带 [${t.q10}, ${t.q90}] 分${sigPart}`
    const kpis = [
      { label: `${t.year} 预测中位`, val: `${t.q50}分`, delta: `${t.exam_type && t.exam_type !== 'self' ? `${t.exam_type} · ` : ''}${c.subject_scheme || '常规'}`, trend: 'flat' },
      { label: '50% 核心预测带', val: `${q25Num}–${q75Num}`, delta: `宽 ${round1(q75Num - q25Num)}分`, trend: 'flat', tone: 'core' },
      { label: '80% 置信区间', val: `${t.q10}–${t.q90}`, delta: `宽 ${round1(t.q90 - t.q10)}分`, trend: 'flat' },
      ...(t.base_line != null ? [{
        label: '常态中位 μ',
        val: `${round1(t.base_line)}分`,
        delta: t.sigma_eb != null ? `波动 ±${round1(t.sigma_eb)}分` : '历史稳健基准',
        trend: 'flat',
      }] : (t.w_q50 != null ? [{
        label: '超国家线中位 W',
        val: `${fmtSigned(t.w_q50, '分')}`,
        delta: t.w_q10 != null && t.w_q90 != null ? `${t.w_q10}–${t.w_q90}分` : undefined,
        trend: 'flat',
      }] : [])),
      { label: '风险分档', val: String(t.risk_tier || '常规'), delta: t.qualitative_signal || (t.discipline_grade ? `学科 ${t.discipline_grade}` : 'Conformal校准'), trend: 'flat' },
      ...(t.p_boom != null ? [{
        label: '真暴热(超上沿)',
        val: `${round1(Number(t.p_boom) * 100)}%`,
        delta: Number(t.p_boom) >= 0.35 ? '高概率撞车' : (Number(t.p_boom) >= 0.20 ? '需关注' : '常态低风险'),
        trend: Number(t.p_boom) >= 0.30 ? 'up' : 'flat',
        pct: Math.max(0, Math.min(100, round1(Number(t.p_boom) * 100))),
        tone: 'warm',
      }] : []),
      ...(t.p_bust != null ? [{
        label: '真爆冷(破下沿)',
        val: `${round1(Number(t.p_bust) * 100)}%`,
        delta: Number(t.p_bust) >= 0.35 ? '高概率捡漏' : (Number(t.p_bust) >= 0.20 ? '需关注' : '常态低概率'),
        trend: Number(t.p_bust) >= 0.30 ? 'down' : 'flat',
        pct: Math.max(0, Math.min(100, round1(Number(t.p_bust) * 100))),
        tone: 'cool',
      }] : []),
    ]
    const tableHeaders = [
      { key: 'year', label: '年份', num: false },
      { key: 'val', label: '分数 / 中位 (分)', num: true },
      { key: 'band', label: '置信区间 [q10, q90]', num: true },
    ]
    const tableRows = [
      ...hist.map((h) => ({
        label: `${h.year} (实际)`,
        year: h.year,
        cells: [
          { text: `${h.value} 分`, num: true },
          { text: '历史真值', num: false },
        ],
      })),
      {
        label: `${t.year} (预测)`,
        year: t.year,
        cells: [
          { text: `${t.q50} 分`, num: true },
          { text: `${t.q10}–${t.q90} 分`, num: true },
        ],
      },
    ]
    return {
      heading,
      sub,
      badgeLabel: 'Conformal 预测',
      badgeSource: 'engine',
      kpis,
      tableHeaders,
      tableRows,
      preferredHeight: 290,
      footLeft: '深蓝为 50% 核心预测带，浅蓝为 80% Split Conformal 置信带（物理域截断），非官方录取线',
      footRight: hist.length
        ? `已衔接 ${hist[0].year}–${hist[hist.length - 1].year} 真实院线${gapNote}${Array.isArray(c.subject_changes) && c.subject_changes.length ? ' · 含改考前数据' : ''}`
        : '基于回测校准快照',
      ariaSummary: `${heading}。${sub}。`,
    }
  }

  return null
}

// ---------- 图表 option（数据全来自 chart payload，source=panel/engine） ----------
export function chartOption(c, dark = false) {
  const meta = deriveChartMeta(c)
  if (!meta) return null

  const token = readChartTokens(dark)
  const reduceMotion =
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(prefers-reduced-motion: reduce)').matches
      : false
  const isMobile =
    typeof window !== 'undefined' && typeof window.innerWidth === 'number'
      ? window.innerWidth <= 768
      : false

  if (c.type === 'line') {
    const validSeries = normalizeLineSeries(c)
    if (validSeries.length === 0) return null

    const years = [...new Set(validSeries.flatMap((s) => s.points.map((p) => p.year)))].sort(
      (a, b) => Number(a) - Number(b)
    )
    const isSingle = validSeries.length === 1

    // R19 + R57：同校同色（色板按校分配）、同校内按专业下标分配 {实线+circle, 虚线+emptyCircle, 点线+rect, 虚线+triangle}
    const schools = [...new Set(validSeries.map((s) => extractSchoolKey(s, c.school)))]
    const colorOfSchool = Object.fromEntries(
      schools.map((sch, i) => [sch, token.palette[i % token.palette.length]])
    )
    const schoolCounters = {}

    const useDirectEndLabel = !isSingle && validSeries.length <= 5 && !isMobile
    const useScrollLegend = !isSingle && (validSeries.length > 5 || isMobile)

    // R58b（用户实测反馈）：多校对比必须默认画出全部序列——此前 >6 条时只勾前 4 条，
    // 「8 所对比」在画布上只剩 3 条线 + 1 个孤立点，与 KPI「18 条」自相矛盾。
    // 过滤仍交给图例（scroll 翻页 + 点击勾选），默认不替用户做裁剪。
    const selectedMap = undefined

    const grid = isMobile
      ? mobileGrid(isSingle ? 28 : 36, 24, { right: isSingle ? 40 : 18 })
      : isSingle
        ? { left: 42, right: 48, top: 28, bottom: 28 }
        : useDirectEndLabel
          ? { left: 42, right: 112, top: 34, bottom: 28 }
          : { left: 42, right: 24, top: 36, bottom: 28 }

    return {
      animation: !reduceMotion,
      animationDuration: 680,
      animationEasing: 'cubicOut',
      aria: {
        enabled: true,
        label: { description: meta.ariaSummary },
      },
      ...(useDirectEndLabel ? { labelLayout: { moveOverlap: 'shiftY' } } : {}),
      tooltip: withTooltipDefault({
        trigger: 'axis',
        backgroundColor: token.tooltipBg,
        borderColor: token.border,
        borderWidth: 1,
        textStyle: { color: token.text, fontSize: 12.5 },
        extraCssText:
          'backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);border-radius:10px;box-shadow:var(--ky-shadow-md);padding:10px 12px;',
        axisPointer: {
          type: 'cross',
          lineStyle: { color: token.axis, type: 'dashed', width: 1 },
          crossStyle: { color: token.axis, type: 'dashed', width: 1 },
          label: {
            backgroundColor: token.axis,
            color: '#FFFFFF',
            fontFamily: token.mono,
            fontSize: 11,
          },
        },
        formatter: (params) => {
          const list = Array.isArray(params) ? params : [params]
          if (!list.length) return ''
          const year = list[0].axisValueLabel ?? list[0].name
          const yearIdx = years.findIndex((y) => String(y) === String(year))
          const prevYear = yearIdx > 0 ? years[yearIdx - 1] : null
          let natlineVal = null

          const rowsHtml = list
            .filter((item) => item.value != null && item.value !== '-')
            .map((item) => {
              const sObj =
                validSeries[item.seriesIndex] ||
                validSeries.find((s) => s.name === item.seriesName)
              const pt = sObj?.points?.find((p) => String(p.year) === String(year))
              const prevPt =
                prevYear != null
                  ? sObj?.points?.find((p) => String(p.year) === String(prevYear))
                  : null
              const val = typeof item.value === 'object' ? item.value?.value : item.value
              // R57b2（复审 A4）：只有相邻年份才显示同比差额，断档年不把跨年差当同比。
              const delta =
                prevPt?.value != null && val != null &&
                prevYear != null && Number(year) - Number(prevYear) === 1
                  ? round1(val - prevPt.value) : null
              if (pt?.natline != null && natlineVal == null) {
                natlineVal = pt.natline
              }

              let deltaHtml = ''
              if (delta != null && !Number.isNaN(delta)) {
                const sign = delta > 0 ? `+${delta}` : `${delta}`
                const cText =
                  delta > 0
                    ? 'var(--ky-up, var(--ky-up-text, #DC2626))'
                    : delta < 0
                      ? 'var(--ky-down, var(--ky-down-text, #059669))'
                      : token.axis
                const cBg =
                  delta > 0
                    ? 'var(--ky-up-bg, rgba(220,38,38,0.08))'
                    : delta < 0
                      ? 'var(--ky-down-bg, rgba(5,150,105,0.08))'
                      : 'transparent'
                deltaHtml = `<span style="margin-left:6px;padding:1px 5px;border-radius:4px;font-family:${token.mono};font-size:11px;font-weight:600;color:${cText};background:${cBg};">${sign}</span>`
              }

              const derivedHtml = pt?.derived
                ? `<span style="margin-left:5px;padding:0 4px;border-radius:3px;border:1px dashed ${token.c4};color:${token.c4};font-size:10px;font-weight:600;">[校线]</span>`
                : ''
              const sourceHtml = pt?.source_label ? `<span>${escHtml(pt.source_label)}</span>` : ''
              const dotColor =
                typeof item.color === 'string' && item.color ? item.color : token.c1

              return `<div style="display:flex;align-items:center;justify-content:space-between;gap:14px;margin-top:5px;">
                <span style="display:inline-flex;align-items:center;gap:6px;color:${token.text};font-size:12px;">
                  <span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${dotColor};"></span>
                  <span>${escHtml(item.seriesName)}</span>${derivedHtml}${sourceHtml}
                </span>
                <span style="display:inline-flex;align-items:center;font-family:${token.mono};font-variant-numeric:tabular-nums;">
                  <strong style="font-size:13px;font-weight:700;color:${token.text};">${val} 分</strong>${deltaHtml}
                </span>
              </div>`
            })
            .join('')

          const singleVal =
            list.length === 1 && list[0]?.value != null
              ? typeof list[0].value === 'object'
                ? list[0].value.value
                : list[0].value
              : null
          const natHtml =
            natlineVal != null
              ? `<div style="margin-top:6px;padding-top:5px;border-top:1px dashed ${token.grid};font-size:11px;color:${token.axis};font-family:${token.mono};">当年国家线：${natlineVal} 分${
                  singleVal != null ? `（超国家线 +${round1(singleVal - natlineVal)} 分）` : ''
                }</div>`
              : ''

          return `<div style="min-width:176px;">
            <div style="font-weight:700;font-size:12.5px;color:${token.text};margin-bottom:4px;font-family:${token.mono};">${escHtml(year)} 年</div>
            ${rowsHtml}${natHtml}
          </div>`
        },
      }),
      legend: isSingle
        ? { show: false }
        // 桌面端系列 <=5 时显式保持 plain，其余及移动端启用 scroll。
        : withLegendDefault({
            show: true,
            top: 0,
            type: useScrollLegend ? 'scroll' : 'plain',
            textStyle: { color: token.axis, fontSize: 11.5 },
            pageTextStyle: { color: token.axis },
            ...(selectedMap ? { selected: selectedMap } : {}),
          }),
      grid,
      xAxis: {
        type: 'category',
        data: years,
        boundaryGap: isSingle ? false : ['6%', '6%'],
        axisLine: { lineStyle: { color: token.grid } },
        axisTick: { show: false },
        axisLabel: {
          color: token.axis,
          fontFamily: token.mono,
          fontSize: 11.5,
          margin: 10,
        },
      },
      yAxis: {
        type: 'value',
        name: '分',
        scale: true,
        splitNumber: 4,
        nameTextStyle: { color: token.axis, fontSize: 11, padding: [0, 24, 0, 0] },
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: {
          color: token.axis,
          fontFamily: token.mono,
          fontSize: 11.5,
        },
        splitLine: {
          lineStyle: { color: token.grid, type: 'dashed' },
        },
        min: (v) => Math.floor((v.min - 5) / 5) * 5,
        max: (v) => Math.ceil((v.max + 5) / 5) * 5,
      },
      series: validSeries.map((s) => {
        const sch = extractSchoolKey(s, c.school)
        const idxInSchool = schoolCounters[sch] || 0
        schoolCounters[sch] = idxInSchool + 1

        const seriesColor = isSingle ? token.c1 : colorOfSchool[sch] || token.c1
        const variant = isSingle
          ? STYLE_VARIANTS[0]
          : STYLE_VARIANTS[idxInSchool % STYLE_VARIANTS.length]

        const data = years.map((y) => {
          const pt = s.points.find((p) => p.year === y)
          if (!pt || pt.value == null) return null
          if (pt.derived) {
            return {
              value: pt.value,
              symbol: 'emptyCircle',
              symbolSize: 7,
            }
          }
          return pt.value
        })

        if (isSingle) {
          return {
            name: s.name,
            type: 'line',
            // R58b：逐年院线是稀疏离散观测，平滑会把缺年画成误导性弯曲；改直线段。
            smooth: false,
            color: seriesColor,
            symbol: 'circle',
            symbolSize: 6,
            lineStyle: { width: 2.5, type: 'solid', color: seriesColor },
            areaStyle: {
              color: {
                type: 'linear',
                x: 0,
                y: 0,
                x2: 0,
                y2: 1,
                colorStops: [
                  { offset: 0, color: withAlpha(seriesColor, 0.16) },
                  { offset: 1, color: withAlpha(seriesColor, 0) },
                ],
              },
            },
            markPoint: {
              symbol: 'roundRect',
              symbolSize: [48, 22],
              label: {
                color: '#FFFFFF',
                fontFamily: token.mono,
                fontSize: 11,
                fontWeight: 600,
                formatter: (p) => `${p.name === 'min' ? '谷' : '峰'} ${p.value}`,
              },
              itemStyle: { color: seriesColor },
              data: [
                { type: 'max', name: 'max' },
                { type: 'min', name: 'min' },
              ],
            },
            endLabel: {
              show: true,
              color: seriesColor,
              fontFamily: token.mono,
              fontSize: 11.5,
              fontWeight: 600,
              formatter: (p) => (p.value != null ? `${p.value}分` : ''),
            },
            emphasis: {
              focus: 'series',
              scale: true,
              lineStyle: { width: 3 },
            },
            data,
          }
        }

        // 多系列：禁 areaStyle / markPoint
        // R58b：只有单点（如某校某专业仅 1 年有数据）时直接标数值，避免变成“消失的线”。
        const singlePoint = s.points.length === 1
        return {
          name: s.name,
          type: 'line',
          smooth: false,
          color: seriesColor,
          symbol: variant.symbol,
          symbolSize: singlePoint ? 8 : 6,
          ...(singlePoint
            ? {
                label: {
                  show: true,
                  position: 'top',
                  color: seriesColor,
                  fontFamily: token.mono,
                  fontSize: 11,
                  fontWeight: 600,
                  formatter: (p) => (p.value != null ? `${p.value}分` : ''),
                },
              }
            : {}),
          lineStyle: { width: 2.5, type: variant.lineType, color: seriesColor },
          endLabel: useDirectEndLabel
            ? {
                show: true,
                color: seriesColor,
                fontFamily: token.mono,
                fontSize: 11,
                fontWeight: 600,
                width: 100,
                overflow: 'truncate',
                formatter: (p) => (p.value != null ? `${p.seriesName} ${p.value}` : ''),
              }
            : { show: false },
          emphasis: {
            focus: 'series',
            blurScope: 'coordinateSystem',
            lineStyle: { width: 3.5 },
          },
          data,
        }
      }),
    }
  }

  // FIX-20261126-01：单年/短序列对比条形图——降序排列 + 动态非零紧凑 Y 轴 + 均值参考线，突出分差对比。
  if (c.type === 'bar') {
    const rawSeries = normalizeLineSeries(c)
    if (rawSeries.length === 0) return null
    const validSeries = [...rawSeries].sort((a, b) => {
      const av = a.points[a.points.length - 1]?.value ?? 0
      const bv = b.points[b.points.length - 1]?.value ?? 0
      return bv - av
    })
    const schools = [...new Set(validSeries.map((s) => extractSchoolKey(s, c.school)))]
    const colorOfSchool = Object.fromEntries(
      schools.map((sch, i) => [sch, token.palette[i % token.palette.length]])
    )
    const vals = validSeries.map((s) => Number(s.points[s.points.length - 1].value))
    const vMin = Math.min(...vals)
    const vMax = Math.max(...vals)
    const span = vMax - vMin
    const padLow = span > 0 ? Math.max(8, Math.round(span * 0.45)) : 20
    const padHigh = span > 0 ? Math.max(4, Math.round(span * 0.25)) : 10
    const yMin = vMin > 0 ? Math.max(0, Math.floor((vMin - padLow) / 5) * 5) : 0
    const yMax = Math.ceil((vMax + padHigh) / 5) * 5
    const singleSchool = schools.length <= 1
    const cats = validSeries.map((s) => displaySeriesName(s))
    const barData = validSeries.map((s, idx) => {
      const pt = s.points[s.points.length - 1]
      const val = Number(pt.value)
      let seriesColor = colorOfSchool[extractSchoolKey(s, c.school)] || token.c1
      if (singleSchool && validSeries.length >= 2) {
        if (val === vMax) seriesColor = token.c2
        else if (val === vMin) seriesColor = token.c3
        else seriesColor = idx % 2 === 0 ? token.c1 : withAlpha(token.c1, 0.72)
      }
      return {
        value: pt.value,
        year: pt.year,
        school: s.school || c.school || null,
        majorName: s.major_name || null,
        itemStyle: { color: seriesColor, borderRadius: [4, 4, 0, 0] },
        label: {
          show: validSeries.length <= 18,
          position: 'top',
          color: val === vMax || val === vMin ? token.text : token.axis,
          fontFamily: token.mono,
          fontSize: 10,
          fontWeight: val === vMax || val === vMin ? 700 : 600,
          formatter: (p) => `${p.value}`,
        },
      }
    })
    return {
      animation: !reduceMotion,
      animationDuration: 620,
      animationEasing: 'cubicOut',
      animationDelay: (idx) => (reduceMotion ? 0 : Math.min(idx * 35, 420)),
      grid: isMobile
        ? mobileGrid(32, 64, { right: 16 })
        : { left: 50, right: 24, top: 36, bottom: 72 },
      tooltip: withTooltipDefault({
        trigger: 'item',
        confine: true,
        backgroundColor: token.tooltipBg,
        borderColor: token.border,
        textStyle: { color: token.text, fontSize: 12 },
        formatter: (p) => {
          const yr = p.data?.year
          const sch = p.data?.school
          const prefix = sch && !String(p.name).startsWith(sch) ? `${sch} · ` : ''
          return `${escHtml(prefix + p.name)}<br/>${yr ? `${yr} 年：` : ''}<b>${p.value} 分</b>`
        },
      }),
      xAxis: {
        type: 'category',
        data: cats,
        axisLabel: {
          color: token.axis,
          fontSize: 10.5,
          interval: 0,
          rotate: cats.length > 5 ? 36 : 0,
          formatter: (v) => (String(v).length > 14 ? `${String(v).slice(0, 13)}…` : v),
        },
        axisLine: { lineStyle: { color: token.grid } },
        axisTick: { show: false },
      },
      yAxis: {
        type: 'value',
        min: yMin,
        max: yMax,
        splitNumber: 4,
        axisLabel: { color: token.axis, fontFamily: token.mono, fontSize: 10.5 },
        splitLine: { lineStyle: { color: token.grid, type: 'dashed' } },
        name: '院线(分)',
        nameTextStyle: { color: token.axis, fontSize: 10.5, align: 'left' },
      },
      series: [
        {
          type: 'bar',
          barMaxWidth: 28,
          barCategoryGap: cats.length > 10 ? '20%' : '35%',
          data: barData,
          emphasis: { focus: 'self' },
        },
      ],
    }
  }

  if (c.type === 'radar') {
    const mappedIndicators = c.indicators.map((ind, idx) => {
      const key = String(ind?.name || `F${idx + 1}`)
      const fm = FACTOR_META[key]
      return {
        name: fm ? fm.label : key,
        max: ind?.max ?? 1,
      }
    })
    const lValues = c.indicators.map((ind, idx) => {
      const key = String(ind?.name || '')
      const group = FACTOR_META[key]?.group || (key.startsWith('B') ? 'B' : 'L')
      const val = Number.isFinite(Number(c.value?.[idx])) ? round1(c.value[idx]) : 0
      return group === 'L' ? val : 0
    })
    const bValues = c.indicators.map((ind, idx) => {
      const key = String(ind?.name || '')
      const group = FACTOR_META[key]?.group || (key.startsWith('B') ? 'B' : 'L')
      const val = Number.isFinite(Number(c.value?.[idx])) ? round1(c.value[idx]) : 0
      return group === 'B' ? val : 0
    })

    return {
      animation: !reduceMotion,
      animationDuration: 680,
      animationEasing: 'cubicOut',
      aria: {
        enabled: true,
        label: { description: meta.ariaSummary },
      },
      tooltip: withTooltipDefault({
        trigger: 'item',
        backgroundColor: token.tooltipBg,
        borderColor: token.border,
        borderWidth: 1,
        textStyle: { color: token.text, fontSize: 12.5 },
        extraCssText:
          'backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);border-radius:10px;box-shadow:var(--ky-shadow-md);padding:10px 12px;',
        formatter: (param) => {
          const isRisk = param.name?.includes('风险')
          const rows = c.indicators
            .map((ind, idx) => {
              const key = String(ind?.name || '')
              const fm = FACTOR_META[key] || {
                label: key,
                group: key.startsWith('B') ? 'B' : 'L',
              }
              if ((isRisk && fm.group !== 'B') || (!isRisk && fm.group !== 'L')) return ''
              const v = Number.isFinite(Number(c.value?.[idx])) ? round1(c.value[idx]) : 0
              return `<div style="display:flex;justify-content:space-between;gap:14px;margin-top:4px;font-size:12px;">
                <span style="color:${token.text};">${escHtml(fm.label)}</span>
                <strong style="font-family:${token.mono};color:${v > 0 ? (isRisk ? token.c4 : token.c3) : token.axis};">${v}</strong>
              </div>`
            })
            .filter(Boolean)
            .join('')
          return `<div style="min-width:168px;">
            <div style="font-weight:700;font-size:12.5px;color:${token.text};margin-bottom:4px;">${escHtml(param.name)}</div>
            ${rows}
          </div>`
        },
      }),
      legend: withLegendDefault({
        show: true,
        top: 0,
        data: ['捡漏利好 (L1–L5)', '风险信号 (B1–B5)'],
        textStyle: { color: token.axis, fontSize: 11.5 },
      }),
      radar: {
        indicator: mappedIndicators,
        radius: isMobile ? '56%' : '62%',
        center: ['50%', '55%'],
        splitNumber: 4,
        axisName: {
          color: token.text,
          fontSize: 11.5,
          fontFamily: token.mono,
        },
        splitLine: {
          lineStyle: { color: token.grid, type: 'dashed' },
        },
        splitArea: {
          areaStyle: {
            color: [withAlpha(token.grid, 0.18), 'transparent'],
          },
        },
        axisLine: {
          lineStyle: { color: token.grid },
        },
      },
      series: [
        {
          name: '捡漏利好 (L1–L5)',
          type: 'radar',
          symbol: 'circle',
          symbolSize: 5,
          color: token.c3,
          lineStyle: { width: 2, type: 'solid', color: token.c3 },
          areaStyle: { color: withAlpha(token.c3, 0.22) },
          data: [{ value: lValues, name: '捡漏利好 (L1–L5)' }],
        },
        {
          name: '风险信号 (B1–B5)',
          type: 'radar',
          symbol: 'emptyCircle',
          symbolSize: 5,
          color: token.c4,
          lineStyle: { width: 2, type: 'dashed', color: token.c4 },
          areaStyle: { color: withAlpha(token.c4, 0.22) },
          data: [{ value: bValues, name: '风险信号 (B1–B5)' }],
        },
      ],
    }
  }

  if (c.type === 'category_bar') {
    const cats = Array.isArray(c.categories) ? c.categories.map((x) => String(x)) : []
    const s0 = Array.isArray(c.series) && c.series[0] ? c.series[0] : null
    const rawVals = Array.isArray(s0?.values) ? s0.values : []
    const pairs = cats
      .map((label, idx) => ({
        label,
        value: Number(rawVals[idx]),
        meta: Array.isArray(c.items_meta) ? c.items_meta[idx] : null,
      }))
      .filter((x) => x.label && Number.isFinite(x.value))
    if (!pairs.length) return null
    const unit = String(c.unit || '')
    const isHoriz = c.orientation !== 'vertical'
    const bucketColors = { 冲: token.c2, 稳: token.c1, 保: token.c3 }
    const data = pairs.map((x, idx) => ({
      value: round1(x.value),
      itemStyle: {
        color: bucketColors[x.meta?.bucket] || token.palette[idx % token.palette.length],
        borderRadius: isHoriz ? [0, 5, 5, 0] : [5, 5, 0, 0],
      },
      extra: x.meta,
    }))
    const dispPairs = isHoriz ? [...pairs].reverse() : pairs
    const dispData = isHoriz ? [...data].reverse() : data
    const labels = dispPairs.map((p) => p.label)
    const fmtCat = (v) => (isMobile && String(v).length > 10 ? String(v).slice(0, 9) + '…' : String(v))
    return {
      animation: !reduceMotion,
      animationDuration: 520,
      aria: { enabled: true, label: { description: meta.ariaSummary } },
      // 横向柱图保留手算 left（配合 axisLabel.width 截断），只在移动端收窄 right；
      // 纵向柱图在移动端用 mobileGrid（left/right 8 + containLabel）。
      grid: isHoriz
        ? (isMobile
            ? { left: 96, right: 8, top: 18, bottom: 26, containLabel: false }
            : { left: 148, right: 48, top: 18, bottom: 26, containLabel: false })
        : (isMobile ? mobileGrid(24, 48, { right: 8 }) : { left: 48, right: 20, top: 24, bottom: 48 }),
      tooltip: withTooltipDefault({
        trigger: 'axis',
        axisPointer: { type: 'shadow' },
        backgroundColor: token.tooltipBg,
        borderColor: token.border,
        borderWidth: 1,
        textStyle: { color: token.text, fontSize: 12.5 },
        formatter: (params) => {
          const p = Array.isArray(params) ? params[0] : params
          if (!p) return ''
          const ex = p.data?.extra
          const extraHtml = ex
            ? `<div style="margin-top:4px;font-size:11.5px;color:${token.axis};">${
                ex.delta != null ? `分差 ${fmtSigned(ex.delta, '分')} · ` : ''
              }${ex.median_line != null ? `中位 ${ex.median_line}分 · ` : ''}${
                ex.quota != null ? `名额 ${ex.quota}` : '名额未公布'
              }</div>`
            : ''
          return `<div><strong style="color:${token.text}">${escHtml(p.name)}</strong><div>${escHtml(s0?.name || '数值')}：<b style="font-family:${token.mono}">${p.value}${escHtml(unit)}</b></div>${extraHtml}</div>`
        },
      }),
      xAxis: isHoriz
        ? {
            type: 'value',
            min: c.zero_baseline !== false ? 0 : undefined,
            axisLabel: { color: token.axis, fontSize: 11, fontFamily: token.mono },
            splitLine: { lineStyle: { color: token.grid, type: 'dashed' } },
          }
        : {
            type: 'category',
            data: labels,
            axisLine: { lineStyle: { color: token.grid } },
            axisLabel: { color: token.axis, fontSize: 11, rotate: labels.length > 6 ? 24 : 0, formatter: fmtCat },
          },
      yAxis: isHoriz
        ? {
            type: 'category',
            data: labels,
            axisLine: { lineStyle: { color: token.grid } },
            axisTick: { show: false },
            axisLabel: { color: token.text, fontSize: isMobile ? 11 : 12, width: isMobile ? 86 : 138, overflow: 'truncate', formatter: fmtCat },
          }
        : {
            type: 'value',
            min: c.zero_baseline !== false ? 0 : undefined,
            name: unit,
            axisLabel: { color: token.axis, fontSize: 11, fontFamily: token.mono },
            splitLine: { lineStyle: { color: token.grid, type: 'dashed' } },
          },
      series: [{
        name: s0?.name || '数值',
        type: 'bar',
        barMaxWidth: 22,
        data: dispData,
        label: {
          show: labels.length <= 16,
          position: isHoriz ? 'right' : 'top',
          color: token.text,
          fontSize: 11,
          fontFamily: token.mono,
          formatter: `{c}${unit}`,
        },
      }],
    }
  }

  if (c.type === 'pie') {
    const slices = Array.isArray(c.slices)
      ? c.slices.filter((s) => s?.name && Number.isFinite(Number(s.value)) && Number(s.value) > 0)
      : []
    if (!slices.length) return null
    const unit = String(c.unit || '')
    return {
      animation: !reduceMotion,
      animationDuration: 560,
      aria: { enabled: true, label: { description: meta.ariaSummary } },
      tooltip: withTooltipDefault({
        trigger: 'item',
        backgroundColor: token.tooltipBg,
        borderColor: token.border,
        borderWidth: 1,
        textStyle: { color: token.text, fontSize: 12.5 },
        formatter: (p) => `<div><strong>${escHtml(p.name)}</strong><div>数量：<b style="font-family:${token.mono}">${p.value}${escHtml(unit)}</b>（${p.percent}%）</div>${p.data?.sub ? `<div style="color:${token.axis};font-size:11.5px;margin-top:2px;">${escHtml(p.data.sub)}</div>` : ''}</div>`,
      }),
      legend: withLegendDefault({
        bottom: 4,
        left: 'center',
        itemWidth: 12,
        itemHeight: 10,
        textStyle: { color: token.text, fontSize: isMobile ? 11 : 12 },
      }),
      series: [{
        name: c.title || '占比',
        type: 'pie',
        radius: isMobile ? ['42%', '68%'] : ['46%', '72%'],
        center: ['50%', isMobile ? '43%' : '46%'],
        avoidLabelOverlap: true,
        itemStyle: { borderColor: dark ? '#232321' : '#FFFFFF', borderWidth: 2, borderRadius: 4 },
        label: {
          show: !isMobile,
          color: token.text,
          fontSize: 12,
          formatter: '{b}\n{d}%',
        },
        data: slices.map((s, idx) => ({
          name: String(s.name),
          value: Number(s.value),
          sub: s.sub || '',
          itemStyle: { color: token.palette[idx % token.palette.length] },
        })),
      }],
    }
  }

  if (c.type === 'scatter') {
    const pts = Array.isArray(c.points)
      ? c.points.filter((p) => p && Number.isFinite(Number(p.delta)) && Number.isFinite(Number(p.score)))
      : []
    if (!pts.length) return null
    const thr = c.thresholds || { rush_min: -15, stable_min: 5, safe_min: 20 }
    const bucketDefs = [
      { key: '冲', name: '冲刺 (冲)', color: token.c2 },
      { key: '稳', name: '稳妥 (稳)', color: token.c1 },
      { key: '保', name: '保底 (保)', color: token.c3 },
    ]
    const allX = pts.map((p) => Number(p.delta))
    const xMin = Math.min(Number(thr.rush_min ?? -15), ...allX) - 4
    const xMax = Math.max(Number(thr.safe_min ?? 20), ...allX) + 6
    const sizeFor = (q) => (q != null && Number(q) > 0
      ? Math.round(Math.max(11, Math.min(28, 10 + Math.sqrt(Number(q)) * 1.4)))
      : 13)
    const series = bucketDefs.map((bd, bi) => {
      const bpts = pts.filter((p) => p.bucket === bd.key)
      return {
        name: bd.name,
        type: 'scatter',
        color: bd.color,
        symbolSize: (val) => val[2],
        label: {
          show: !isMobile && pts.length <= 12,
          position: 'top',
          color: token.text,
          fontSize: 11,
          formatter: (par) => par.data?.shortLabel || '',
        },
        labelLayout: { hideOverlap: true },
        data: bpts.map((p) => {
          const hasQ = p.quota != null && Number(p.quota) > 0
          return {
            value: [round1(p.delta), round1(p.score), sizeFor(p.quota)],
            shortLabel: p.school,
            metaPoint: p,
            itemStyle: {
              color: hasQ ? withAlpha(bd.color, 0.85) : withAlpha(bd.color, 0.25),
              borderColor: bd.color,
              borderWidth: hasQ ? 1.5 : 2,
              borderType: hasQ ? 'solid' : 'dashed',
            },
          }
        }),
        ...(bi === 0 ? {
          markLine: {
            silent: true,
            symbol: ['none', 'none'],
            lineStyle: { color: token.nat, type: 'dashed', width: 1 },
            label: { color: token.axis, fontSize: 10.5, formatter: '{b}' },
            data: [
              { xAxis: Number(thr.stable_min ?? 5), name: `稳线 +${thr.stable_min ?? 5}` },
              { xAxis: Number(thr.safe_min ?? 20), name: `保线 +${thr.safe_min ?? 20}` },
            ],
          },
        } : {}),
      }
    })
    return {
      animation: !reduceMotion,
      animationDuration: 560,
      aria: { enabled: true, label: { description: meta.ariaSummary } },
      grid: isMobile ? mobileGrid(44, 42) : { left: 48, right: 24, top: 44, bottom: 42 },
      legend: withLegendDefault({ top: 4, textStyle: { color: token.text, fontSize: 11.5 } }),
      tooltip: withTooltipDefault({
        trigger: 'item',
        backgroundColor: token.tooltipBg,
        borderColor: token.border,
        borderWidth: 1,
        textStyle: { color: token.text, fontSize: 12 },
        formatter: (par) => {
          const p = par.data?.metaPoint
          if (!p) return ''
          return `<div style="min-width:170px;">
            <div style="font-weight:700;color:${token.text};">${escHtml(p.school)} ${escHtml(p.major_code || '')} [${escHtml(p.bucket)}]</div>
            <div style="margin-top:4px;font-size:12px;">预估分差：<b>${fmtSigned(p.delta, '分')}</b> · MCDA：<b>${p.score}</b></div>
            <div style="font-size:11.5px;color:${token.axis};margin-top:2px;">院线中位：${p.median_line ?? '—'} · 名额：${p.quota != null ? p.quota : '未公布'}${p.retest_ratio != null ? ` · 复录比 ${p.retest_ratio}` : ''}</div>
          </div>`
        },
      }),
      xAxis: {
        type: 'value',
        name: c.x_label || '分差 Δ',
        nameLocation: 'middle',
        nameGap: 24,
        min: Math.floor(xMin),
        max: Math.ceil(xMax),
        nameTextStyle: { color: token.axis, fontSize: 11 },
        axisLabel: { color: token.axis, fontSize: 11, fontFamily: token.mono },
        splitLine: { lineStyle: { color: token.grid, type: 'dashed' } },
      },
      yAxis: {
        type: 'value',
        name: c.y_label || 'MCDA 分',
        min: 0,
        max: 105,
        nameTextStyle: { color: token.axis, fontSize: 11 },
        axisLabel: { color: token.axis, fontSize: 11, fontFamily: token.mono },
        splitLine: { lineStyle: { color: token.grid, type: 'dashed' } },
      },
      series,
    }
  }

  if (c.type === 'forecast_band') {
    const t = c.target
    if (!t || !Number.isFinite(Number(t.q10)) || !Number.isFinite(Number(t.q50)) || !Number.isFinite(Number(t.q90))) {
      return null
    }
    const hist = Array.isArray(c.history)
      ? c.history
          .filter((h) => h && h.year != null && Number.isFinite(Number(h.value)))
          .map((h) => ({ year: Number(h.year), value: round1(h.value) }))
          .sort((a, b) => a.year - b.year)
      : []
    const cats = [...hist.map((h) => String(h.year)), `${t.year}预测`]
    const allNums = [...hist.map((h) => h.value), Number(t.q10), Number(t.q50), Number(t.q90)]
    if (t.nat_line != null && Number.isFinite(Number(t.nat_line))) allNums.push(Number(t.nat_line))
    if (t.user_score != null && Number.isFinite(Number(t.user_score))) allNums.push(Number(t.user_score))
    const vMin = Math.min(...allNums)
    const vMax = Math.max(...allNums)
    const yMin = Math.max(0, Math.floor((vMin - 15) / 5) * 5)
    const yMax = Math.ceil((vMax + 15) / 5) * 5

    const histSeriesData = [...hist.map((h) => h.value), null]
    const lastHist = hist.length ? hist[hist.length - 1].value : null
    const q50Data = hist.length
      ? [...hist.slice(0, -1).map(() => null), lastHist, round1(t.q50)]
      : [round1(t.q50)]
    const bandBase = hist.length
      ? [...hist.slice(0, -1).map(() => null), lastHist, round1(t.q10)]
      : [round1(t.q10)]
    const bandSpan = hist.length
      ? [...hist.slice(0, -1).map(() => null), 0, round1(Number(t.q90) - Number(t.q10))]
      : [round1(Number(t.q90) - Number(t.q10))]

    const q25Val = Number.isFinite(Number(t.q25))
      ? round1(t.q25)
      : round1(Number(t.q50) - 0.5 * (Number(t.q50) - Number(t.q10)))
    const q75Val = Number.isFinite(Number(t.q75))
      ? round1(t.q75)
      : round1(Number(t.q50) + 0.5 * (Number(t.q90) - Number(t.q50)))
    const innerBase = hist.length
      ? [...hist.slice(0, -1).map(() => null), lastHist, q25Val]
      : [q25Val]
    const innerSpan = hist.length
      ? [...hist.slice(0, -1).map(() => null), 0, round1(Math.max(0, q75Val - q25Val))]
      : [round1(Math.max(0, q75Val - q25Val))]

    const markLines = []
    const chgList = Array.isArray(c.subject_changes) ? c.subject_changes : []
    const chgByYear = new Map(chgList.filter((sc) => sc && sc.to_year != null).map((sc) => [String(sc.to_year), sc]))
    const firstChgYr = chgList.length ? Math.min(...chgList.map((sc) => Number(sc.to_year)).filter(Number.isFinite)) : null
    if (t.nat_line != null && Number.isFinite(Number(t.nat_line))) {
      markLines.push({
        yAxis: Number(t.nat_line),
        label: {
          position: 'insideEndTop',
          distance: 4,
          color: token.axis,
          fontSize: 11,
          backgroundColor: withAlpha(token.tooltipBg || '#ffffff', 0.85),
          padding: [1, 4],
          borderRadius: 3,
          formatter: `${t.nat_ref_year ? t.nat_ref_year : '参考'}国家线 ${t.nat_line}`,
        },
      })
    }
    if (t.base_line != null && Number.isFinite(Number(t.base_line))) {
      markLines.push({
        yAxis: Number(t.base_line),
        name: `常态中位 ${round1(t.base_line)}`,
        lineStyle: { color: '#64748b', type: 'dashed', width: 1.2 },
        label: {
          position: 'insideStartBottom',
          distance: 3,
          color: '#475569',
          fontSize: 10.5,
          backgroundColor: withAlpha(token.tooltipBg || '#ffffff', 0.86),
          padding: [1, 4],
          borderRadius: 3,
          formatter: `常态中位 μ ${round1(t.base_line)}${t.sigma_eb != null ? ` (±${round1(t.sigma_eb)})` : ''}`,
        },
      })
    }
    if (t.user_score != null && Number.isFinite(Number(t.user_score))) {
      markLines.push({
        yAxis: Number(t.user_score),
        name: `目标分 ${t.user_score}`,
        lineStyle: { color: token.c2, type: 'dashed', width: 1.5 },
        label: { position: 'insideStartTop', color: token.c2, fontSize: 11, formatter: `目标分 ${t.user_score}` },
      })
    }
    for (const sc of chgList) {
      const yStr = String(sc.to_year)
      if (cats.includes(yStr)) {
        markLines.push({
          xAxis: yStr,
          name: `${sc.change_type || '改考'}`,
          lineStyle: { color: '#d97706', type: 'dashed', width: 1.5 },
          label: {
            position: 'insideEndTop',
            color: '#b45309',
            fontSize: 10.5,
            backgroundColor: withAlpha(token.tooltipBg || '#ffffff', 0.9),
            padding: [1, 4],
            borderRadius: 3,
            formatter: `${sc.change_type || '改考'}`,
          },
        })
      }
    }
    const natMark = markLines.length
      ? {
          silent: true,
          symbol: ['none', 'none'],
          lineStyle: { color: token.nat, type: 'dotted', width: 1.5 },
          data: markLines,
        }
      : undefined

    return {
      animation: !reduceMotion,
      animationDuration: 580,
      aria: { enabled: true, label: { description: meta.ariaSummary } },
      grid: isMobile ? mobileGrid(44, 32, { right: 12 }) : { left: 48, right: 26, top: 44, bottom: 32 },
      legend: withLegendDefault({
        top: 4,
        data: [...(hist.length ? ['历年实际院线'] : []), '预测中位 q50'],
        textStyle: { color: token.text, fontSize: 11.5 },
      }),
      tooltip: withTooltipDefault({
        trigger: 'axis',
        backgroundColor: token.tooltipBg,
        borderColor: token.border,
        borderWidth: 1,
        textStyle: { color: token.text, fontSize: 12 },
        formatter: (params) => {
          const list = Array.isArray(params) ? params : [params]
          const lbl = list[0]?.axisValue || ''
          const hItem = list.find((x) => x.seriesName === '历年实际院线' && x.value != null)
          const fItem = list.find((x) => x.seriesName === '预测中位 q50' && x.value != null)
          if (String(lbl).includes('预测') && fItem) {
            return `<div><strong>${escHtml(lbl)}</strong>
              <div>中位估计 (q50)：<b style="font-family:${token.mono}">${t.q50} 分</b></div>
              <div>50% 核心带：<b style="font-family:${token.mono}">${q25Val}–${q75Val} 分</b> <span style="color:${token.axis};font-size:11px;">(宽 ${round1(q75Val - q25Val)})</span></div>
              <div>80% 置信带：<b style="font-family:${token.mono}">${t.q10}–${t.q90} 分</b> <span style="color:${token.axis};font-size:11px;">(宽 ${round1(Number(t.q90) - Number(t.q10))})</span></div>
              ${t.w_q10 != null && t.w_q90 != null ? `<div style="color:${token.axis};font-size:11.5px;">超国家线 W：${t.w_q10}–${t.w_q90} 分</div>` : ''}
            </div>`
          }
          if (hItem) {
            const scHit = chgByYear.get(String(lbl))
            const yrNum = Number(lbl)
            let chgNote = ''
            if (scHit) {
              const sig = scHit.from_signature && scHit.to_signature ? `（${escHtml(scHit.from_signature)}→${escHtml(scHit.to_signature)}）` : ''
              chgNote = `<div style="color:#d97706;font-size:11px;">改考变动：${escHtml(scHit.change_type || '科目变更')}${sig}</div>`
            } else if (firstChgYr != null && Number.isFinite(yrNum) && yrNum < firstChgYr) {
              chgNote = `<div style="color:${token.axis};font-size:11px;">口径：改考前（作底盘锚点保留）</div>`
            }
            return `<div><strong>${escHtml(lbl)} 年</strong><div>实际复试线：<b style="font-family:${token.mono}">${hItem.value} 分</b></div>${chgNote}</div>`
          }
          return ''
        },
      }),
      xAxis: {
        type: 'category',
        data: cats,
        axisLine: { lineStyle: { color: token.grid } },
        axisLabel: { color: token.axis, fontSize: 11 },
      },
      yAxis: {
        type: 'value',
        min: yMin,
        max: yMax,
        name: '总分',
        nameTextStyle: { color: token.axis, fontSize: 11 },
        axisLabel: { color: token.axis, fontSize: 11, fontFamily: token.mono },
        splitLine: { lineStyle: { color: token.grid, type: 'dashed' } },
      },
      series: [
        ...(hist.length ? [{
          name: '历年实际院线',
          type: 'line',
          data: histSeriesData,
          color: token.c3,
          symbol: 'circle',
          symbolSize: 7,
          lineStyle: { width: 2.5, color: token.c3 },
        }] : []),
        {
          name: '_band_base',
          type: 'line',
          stack: 'conformal_band',
          data: bandBase,
          symbol: 'none',
          lineStyle: { opacity: 0 },
          areaStyle: { color: 'transparent' },
          silent: true,
          tooltip: { show: false },
        },
        {
          name: '_band_span',
          type: 'line',
          stack: 'conformal_band',
          data: bandSpan,
          symbol: 'none',
          lineStyle: { opacity: 0 },
          areaStyle: { color: withAlpha(token.c1, 0.14) },
          silent: true,
          tooltip: { show: false },
        },
        {
          name: '_inner_band_base',
          type: 'line',
          stack: 'conformal_inner_band',
          data: innerBase,
          symbol: 'none',
          lineStyle: { opacity: 0 },
          areaStyle: { color: 'transparent' },
          silent: true,
          tooltip: { show: false },
        },
        {
          name: '_inner_band_span',
          type: 'line',
          stack: 'conformal_inner_band',
          data: innerSpan,
          symbol: 'none',
          lineStyle: { opacity: 0 },
          areaStyle: { color: withAlpha(token.c1, 0.30) },
          silent: true,
          tooltip: { show: false },
        },
        {
          name: '预测中位 q50',
          type: 'line',
          data: q50Data,
          color: token.c1,
          symbol: 'diamond',
          symbolSize: 9,
          lineStyle: { width: 2.5, type: 'dashed', color: token.c1 },
          markLine: natMark,
        },
      ],
    }
  }

  return null
}

/**
 * S3：爆冷/暴热 × 预期门槛四象限气泡图（供 BoomBustRadar 交互展示）。
 * X 轴 = 2027 预期分 (raw_q50_ref)，Y 轴 = 净爆冷倾向 (p_bust - p_boom) * 100%，气泡大小 = 计划名额。
 */
export function buildBoomBustQuadrantOption(items, { dark = false, isMobile = false } = {}) {
  const rows = (Array.isArray(items) ? items : []).filter(
    (r) => r && Number.isFinite(Number(r.raw_q50_ref)) && (r.p_bust != null || r.p_boom != null),
  )
  if (!rows.length) return null
  const token = readChartTokens(dark)
  const xs = rows.map((r) => Number(r.raw_q50_ref))
  const sortedX = [...xs].sort((a, b) => a - b)
  const medX = sortedX[Math.floor(sortedX.length / 2)]

  const groups = {
    '985': { color: token.c2, pts: [] },
    '211': { color: token.c1, pts: [] },
    '双一流': { color: token.c6, pts: [] },
    '其他': { color: token.c4, pts: [] },
  }
  for (const r of rows) {
    const tiers = Array.isArray(r.school_tiers) ? r.school_tiers : []
    const gk = tiers.includes('985') ? '985' : (tiers.includes('211') ? '211' : (tiers.includes('双一流') ? '双一流' : '其他'))
    const x = round1(r.raw_q50_ref)
    const pb = Number(r.p_boom || 0)
    const pu = Number(r.p_bust || 0)
    const netBustPct = round1((pu - pb) * 100)
    const plan = Number(r.plan_count_next ?? r.plan_count_latest ?? 12)
    groups[gk].pts.push({
      value: [x, netBustPct, Math.max(4, Math.min(80, plan))],
      raw: r,
    })
  }

  const series = Object.entries(groups)
    .filter(([, g]) => g.pts.length > 0)
    .map(([name, g], idx) => ({
      name,
      type: 'scatter',
      data: g.pts,
      symbolSize: (val) => Math.max(10, Math.min(28, 7 + Math.sqrt(Number(val[2] || 10)) * 2.4)),
      itemStyle: {
        color: withAlpha(g.color, 0.82),
        borderColor: g.color,
        borderWidth: 1.5,
      },
      emphasis: { focus: 'self', scale: 1.25 },
      markLine: idx === 0
        ? {
            silent: true,
            symbol: ['none', 'none'],
            lineStyle: { color: token.axis, type: 'dashed', width: 1 },
            data: [
              { yAxis: 0, label: { formatter: '↑ 捡漏回调区 / ↓ 暴热踩踏区', position: 'insideEndTop', color: token.axis, fontSize: 10.5 } },
              { xAxis: medX, label: { formatter: `门槛中位 ${medX}`, position: 'insideEndTop', color: token.axis, fontSize: 10.5 } },
            ],
          }
        : undefined,
    }))

  return {
    animationDuration: 360,
    grid: isMobile ? mobileGrid(36, 34) : { left: 52, right: 24, top: 36, bottom: 34 },
    legend: withLegendDefault({ top: 4, textStyle: { color: token.text, fontSize: 11 } }),
    tooltip: withTooltipDefault({
      trigger: 'item',
      backgroundColor: token.tooltipBg,
      borderColor: token.border,
      textStyle: { color: token.text, fontSize: 12 },
      formatter: (p) => {
        const r = p?.data?.raw
        if (!r) return ''
        const pu = r.p_bust != null ? `${(Number(r.p_bust) * 100).toFixed(1)}%` : '—'
        const pb = r.p_boom != null ? `${(Number(r.p_boom) * 100).toFixed(1)}%` : '—'
        return `<div><strong>${escHtml(r.school_name)} · ${escHtml(r.major_code)}</strong>
          <div style="font-size:11.5px;color:${token.axis}">${escHtml(r.major_name || '')}</div>
          <div>2027 预期：<b>${r.raw_q50_ref}</b>（${r.raw_q10_ref ?? '—'}–${r.raw_q90_ref ?? '—'}）</div>
          <div>爆冷(降≥15) <b>${pu}</b> · 暴热(涨≥15) <b>${pb}</b> · 点击算分</div>
        </div>`
      },
    }),
    xAxis: {
      type: 'value',
      name: '2027 预期分 (q50)',
      nameLocation: 'middle',
      nameGap: 20,
      scale: true,
      nameTextStyle: { color: token.axis, fontSize: 11 },
      axisLabel: { color: token.axis, fontSize: 11, fontFamily: token.mono },
      splitLine: { lineStyle: { color: token.grid, type: 'dashed' } },
    },
    yAxis: {
      type: 'value',
      name: '净爆冷倾向 (%)',
      nameTextStyle: { color: token.axis, fontSize: 11 },
      axisLabel: { color: token.axis, fontSize: 11, fontFamily: token.mono, formatter: '{value}%' },
      splitLine: { lineStyle: { color: token.grid, type: 'dashed' } },
    },
    series,
  }
}

/**
 * S3：数据中台 4 院校层次 × 8 数据域覆盖率热力图（供 Admin DataTab 使用）。
 */
export function buildCoverageHeatmapOption(matrix, { dark = false } = {}) {
  if (!matrix?.available || !Array.isArray(matrix.cells) || !matrix.cells.length) return null
  const token = readChartTokens(dark)
  const xLabels = (matrix.domains || []).map((d) => d.label)
  const yLabels = (matrix.tiers || []).map((t) => t.label)
  const data = matrix.cells.map((c) => ({
    value: [c.domain_idx, c.tier_idx, Number(c.pct || 0)],
    covered: c.covered,
    total: c.total,
    domain: xLabels[c.domain_idx] || c.domain,
    tier: yLabels[c.tier_idx] || c.tier,
  }))
  return {
    animationDuration: 300,
    grid: { left: 72, right: 18, top: 14, bottom: 54 },
    tooltip: {
      position: 'top',
      backgroundColor: token.tooltipBg,
      borderColor: token.border,
      textStyle: { color: token.text, fontSize: 12 },
      formatter: (p) => {
        const d = p?.data
        if (!d) return ''
        return `<div><strong>${escHtml(d.tier)} · ${escHtml(d.domain)}</strong>
          <div>覆盖率：<b>${d.value[2]}%</b>（${d.covered} / ${d.total} 校）</div></div>`
      },
    },
    xAxis: {
      type: 'category',
      data: xLabels,
      splitArea: { show: true },
      axisLabel: { color: token.axis, fontSize: 11, interval: 0, rotate: 16 },
    },
    yAxis: {
      type: 'category',
      data: yLabels,
      splitArea: { show: true },
      axisLabel: { color: token.text, fontSize: 11.5 },
    },
    visualMap: {
      min: 0,
      max: 100,
      calculable: false,
      orient: 'horizontal',
      left: 'center',
      bottom: 0,
      itemWidth: 12,
      itemHeight: 110,
      textStyle: { color: token.axis, fontSize: 10.5 },
      inRange: {
        color: ['#FEE2E2', '#FDE68A', '#86EFAC', '#16A34A'],
      },
    },
    series: [{
      name: '覆盖率',
      type: 'heatmap',
      data,
      label: {
        show: true,
        color: '#0F172A',
        fontSize: 11,
        fontFamily: token.mono,
        formatter: (p) => `${p.data.value[2]}%`,
      },
      emphasis: {
        itemStyle: { shadowBlur: 6, shadowColor: 'rgba(0,0,0,0.22)' },
      },
    }],
  }
}
