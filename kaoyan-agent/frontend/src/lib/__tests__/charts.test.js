import { describe, it, expect } from 'vitest'
import {
  deriveChartMeta,
  chartOption,
  buildBoomBustQuadrantOption,
  buildCoverageHeatmapOption,
} from '../../charts/optionBuilders'

describe('charts/optionBuilders', () => {
  it('derives single-series line metadata and dark option cleanly', () => {
    const chart = {
      type: 'line',
      school: '华中科技大学',
      series: [{
        name: '081200 计算机科学与技术',
        points: [
          { year: 2024, value: 335, natline: 273 },
          { year: 2025, value: 345, natline: 273 },
          { year: 2026, value: 340, natline: 266 },
        ],
      }],
    }
    const meta = deriveChartMeta(chart)
    expect(meta).not.toBeNull()
    expect(meta.heading).toContain('华中科技大学')
    expect(meta.heading).toContain('近 3 年院线走势')
    expect(meta.kpis.length).toBeGreaterThanOrEqual(4)
    expect(meta.tableRows).toHaveLength(3)

    const lightOpt = chartOption(chart, false)
    const darkOpt = chartOption(chart, true)
    expect(lightOpt.series.length).toBeGreaterThanOrEqual(1)
    expect(darkOpt.xAxis.axisLabel.color).toBeTruthy()
    expect(darkOpt.series[0].type).toBe('line')
    expect(darkOpt.series.every((s) => !s.markLine)).toBe(true)
  })

  it('builds radar option from 10-factor vector', () => {
    const chart = {
      type: 'radar',
      source: 'engine',
      indicators: ['L1', 'L2', 'L3', 'L4', 'L5', 'B1', 'B2', 'B3', 'B4', 'B5'],
      value: [1, 0.5, 0, 1, 0.5, 0, 0.5, 0, 0, 0],
    }
    const meta = deriveChartMeta(chart)
    const opt = chartOption(chart, false)
    expect(meta).not.toBeNull()
    expect(opt.series.length).toBeGreaterThanOrEqual(1)
    expect(opt.series[0].type).toBe('radar')
  })

  it('renders historical points with their own codes and sources', () => {
    const chart = {
      type: 'line', school: '长安大学', source: 'panel_and_history',
      series: [
        { name: '085404', points: [{ year: 2026, value: 346 }] },
        { name: '085400-02', points: [
          { year: 2024, value: 320, source_label: '转载对照' },
          { year: 2025, value: 320, source_label: '校方原文' },
        ] },
      ],
    }
    const meta = deriveChartMeta(chart)
    expect(meta.heading).toContain('历年复试线对照')
    expect(meta.tableRows.map((row) => row.year)).toEqual([2024, 2025, 2026])
    expect(meta.tableRows[0].cells.some(({ text }) => text === '320 分 · 转载对照')).toBe(true)
    expect(meta.kpis).toEqual([])
    const option = chartOption(chart, false)
    expect(option.series.map((series) => series.name)).toEqual(['085404', '085400-02'])
    const tooltip = option.tooltip.formatter({ axisValueLabel: '2024', seriesIndex: 1, seriesName: '085400-02', value: 320 })
    expect(tooltip).toContain('085400-02')
    expect(tooltip).toContain('转载对照')
  })

  it('builds category_bar, pie, scatter and forecast_band options cleanly', () => {
    const barChart = {
      type: 'category_bar',
      title: 'Top 省份覆盖院校',
      unit: '所',
      zero_baseline: true,
      categories: ['北京', '江苏'],
      series: [{ name: '覆盖院校数', values: [35, 29] }],
    }
    const barMeta = deriveChartMeta(barChart)
    const barOpt = chartOption(barChart, true)
    expect(barMeta.tableRows[0].label).toBe('北京')
    expect(barOpt.xAxis.min).toBe(0)
    expect(barOpt.series[0].type).toBe('bar')

    const pieChart = {
      type: 'pie',
      title: '408 占比',
      unit: '项',
      slices: [{ name: '含 408', value: 120 }, { name: '自命题', value: 280 }],
    }
    expect(deriveChartMeta(pieChart).tableRows).toHaveLength(2)
    expect(chartOption(pieChart, false).series[0].type).toBe('pie')

    const scChart = {
      type: 'scatter',
      thresholds: { rush_min: -15, stable_min: 5, safe_min: 20 },
      points: [
        { school: '西北工业大学', major_code: '081200', bucket: '冲', delta: -3.5, score: 62.1, quota: null },
        { school: '西安电子科技大学', major_code: '085404', bucket: '稳', delta: 9.0, score: 74.5, quota: 65 },
      ],
    }
    const scOpt = chartOption(scChart, false)
    expect(scOpt.series).toHaveLength(3)
    expect(scOpt.series[0].data[0].itemStyle.borderType).toBe('dashed')
    expect(scOpt.series[0].markLine.data).toEqual([
      { xAxis: 5, name: '稳线 +5' },
      { xAxis: 20, name: '保线 +20' },
    ])

    const bandChart = {
      type: 'forecast_band',
      school: '华中科技大学',
      major_code: '081200',
      subject_scheme: '408',
      history: [{ year: 2024, value: 335 }, { year: 2025, value: 330 }],
      target: { year: 2027, q10: 318, q50: 334, q90: 352, nat_line: 273 },
    }
    const bandMeta = deriveChartMeta(bandChart)
    const bandOpt = chartOption(bandChart, false)
    expect(bandMeta.tableRows).toHaveLength(3)
    expect(bandOpt.yAxis.min).toBeGreaterThan(200)
    const median = bandOpt.series.find((s) => s.name === '预测中位 q50')
    expect(median?.markLine.data[0].yAxis).toBe(273)
    expect(median?.markLine.data[0].label?.position).toBe('insideEndTop')
    expect(median?.markLine.data[0].label?.formatter).toContain('273')
    expect(bandOpt.series.some((s) => s.name === '_inner_band_span')).toBe(true)
  })

  it('builds boom/bust 4-quadrant bubble option and coverage heatmap option', () => {
    const qOpt = buildBoomBustQuadrantOption([
      { school_name: '华中科技大学', major_code: '085404', major_name: '计算机技术', school_tiers: ['985', '211'], raw_q50_ref: 355, raw_q10_ref: 338, raw_q90_ref: 372, p_bust: 0.32, p_boom: 0.08, plan_count_next: 45 },
      { school_name: '西安电子科技大学', major_code: '085404', major_name: '计算机技术', school_tiers: ['211'], raw_q50_ref: 340, raw_q10_ref: 325, raw_q90_ref: 358, p_bust: 0.06, p_boom: 0.35, plan_count_next: 80 },
    ])
    expect(qOpt).not.toBeNull()
    expect(qOpt.series.length).toBe(2)
    expect(qOpt.series[0].type).toBe('scatter')

    const hOpt = buildCoverageHeatmapOption({
      available: true,
      tiers: [{ key: '985', label: '985高校' }],
      domains: [{ key: 'plan_2027', label: '2027计划' }, { key: 'admission_obs', label: '拟录观测' }],
      cells: [
        { tier_idx: 0, domain_idx: 0, tier: '985', domain: 'plan_2027', covered: 39, total: 39, pct: 100 },
        { tier_idx: 0, domain_idx: 1, tier: '985', domain: 'admission_obs', covered: 1, total: 39, pct: 2.6 },
      ],
    })
    expect(hOpt).not.toBeNull()
    expect(hOpt.series[0].type).toBe('heatmap')
    expect(hOpt.series[0].data).toHaveLength(2)
  })
})
