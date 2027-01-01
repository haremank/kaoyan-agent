// Okabe-Ito colorblind-safe ECharts dual themes (`ky-light` / `ky-dark`).
const REGISTERED = new WeakSet()

export const KY_LIGHT_PALETTE = ['#0072B2', '#D55E00', '#009E73', '#CC79A7', '#E69F00', '#56B4E9']
export const KY_DARK_PALETTE = ['#38BDF8', '#FB923C', '#34D399', '#F472B6', '#FBBF24', '#A78BFA']

export function buildKyLightTheme() {
  return {
    color: KY_LIGHT_PALETTE,
    backgroundColor: 'transparent',
    textStyle: {
      fontFamily: '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif',
      color: '#0F172A',
    },
    axisPointer: { lineStyle: { color: '#64748B' } },
    categoryAxis: {
      axisLine: { lineStyle: { color: '#CBD5E1' } },
      axisLabel: { color: '#475569' },
      splitLine: { show: false },
    },
    valueAxis: {
      axisLine: { show: false },
      axisLabel: { color: '#475569' },
      splitLine: { lineStyle: { color: '#E2E8F0', type: 'dashed' } },
    },
    tooltip: {
      backgroundColor: 'rgba(255, 255, 255, 0.96)',
      borderColor: '#CBD5E1',
      textStyle: { color: '#0F172A' },
    },
  }
}

export function buildKyDarkTheme() {
  return {
    color: KY_DARK_PALETTE,
    backgroundColor: 'transparent',
    textStyle: {
      fontFamily: '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif',
      color: '#F1F5F9',
    },
    axisPointer: { lineStyle: { color: '#94A3B8' } },
    categoryAxis: {
      axisLine: { lineStyle: { color: '#334155' } },
      axisLabel: { color: '#CBD5E1' },
      splitLine: { show: false },
    },
    valueAxis: {
      axisLine: { show: false },
      axisLabel: { color: '#CBD5E1' },
      splitLine: { lineStyle: { color: '#1E293B', type: 'dashed' } },
    },
    tooltip: {
      backgroundColor: 'rgba(17, 24, 39, 0.96)',
      borderColor: '#334155',
      textStyle: { color: '#F1F5F9' },
    },
  }
}

export function ensureKyThemes(echarts) {
  if (!echarts || typeof echarts.registerTheme !== 'function') return
  if (REGISTERED.has(echarts)) return
  echarts.registerTheme('ky-light', buildKyLightTheme())
  echarts.registerTheme('ky-dark', buildKyDarkTheme())
  REGISTERED.add(echarts)
}

export function prefersReducedMotion() {
  if (typeof window === 'undefined' || !window.matchMedia) return false
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches
}
