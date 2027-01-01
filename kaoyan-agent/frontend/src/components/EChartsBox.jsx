import React, { forwardRef, memo, useEffect, useImperativeHandle, useMemo, useRef } from 'react'
import { ensureKyThemes, prefersReducedMotion } from '../charts/echartsTheme'

// Hardened ECharts 6 React wrapper:
// - React.memo + no render-time ref mutations
// - Built-in Okabe-Ito `ky-light` / `ky-dark` theme support
// - `replaceMerge` support to eliminate ghost series
// - Size-deduped ResizeObserver with 100ms debounce
// - Default `aria.enabled: true` & `prefers-reduced-motion` compliance
const EChartsBox = forwardRef(function EChartsBox(
  {
    echarts,
    option,
    theme,
    notMerge = false,
    replaceMerge,
    opts,
    style,
    className,
    onEvents,
    onChartReady,
  },
  ref,
) {
  const domRef = useRef(null)
  const instRef = useRef(null)
  const eventsRef = useRef(onEvents)
  const readyRef = useRef(onChartReady)
  const lastSizeRef = useRef({ w: 0, h: 0 })

  useEffect(() => {
    eventsRef.current = onEvents
  }, [onEvents])

  useEffect(() => {
    readyRef.current = onChartReady
  }, [onChartReady])

  useImperativeHandle(ref, () => ({
    getEchartsInstance: () => instRef.current,
  }), [])

  const resolvedTheme = theme || undefined

  useEffect(() => {
    const el = domRef.current
    if (!el || !echarts) return undefined
    ensureKyThemes(echarts)
    const inst = echarts.init(el, resolvedTheme, opts || { renderer: 'canvas' })
    instRef.current = inst
    lastSizeRef.current = { w: el.clientWidth, h: el.clientHeight }
    if (readyRef.current) readyRef.current(inst)

    let timer = 0
    let ro = null
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(() => {
        const w = el.clientWidth
        const h = el.clientHeight
        if (w <= 0 || h <= 0) return
        if (w === lastSizeRef.current.w && h === lastSizeRef.current.h) return
        lastSizeRef.current = { w, h }
        if (timer) window.clearTimeout(timer)
        timer = window.setTimeout(() => {
          if (instRef.current && !instRef.current.isDisposed?.()) {
            instRef.current.resize()
          }
        }, 100)
      })
      ro.observe(el)
    }

    return () => {
      if (timer) window.clearTimeout(timer)
      if (ro) ro.disconnect()
      if (instRef.current && !instRef.current.isDisposed?.()) {
        instRef.current.dispose()
      }
      instRef.current = null
    }
  }, [echarts, resolvedTheme]) // eslint-disable-line react-hooks/exhaustive-deps

  const mergedOption = useMemo(() => {
    if (!option || typeof option !== 'object') return option
    const reduced = prefersReducedMotion()
    return {
      ...option,
      animation: reduced ? false : (option.animation ?? true),
      aria: { enabled: true, ...(option.aria || {}) },
    }
  }, [option])

  useEffect(() => {
    const inst = instRef.current
    if (!inst || !mergedOption || inst.isDisposed?.()) return
    const cfg = replaceMerge
      ? { notMerge: false, replaceMerge }
      : { notMerge: !!notMerge }
    inst.setOption(mergedOption, cfg)
  }, [echarts, mergedOption, notMerge, replaceMerge, resolvedTheme])

  const eventKey = onEvents ? Object.keys(onEvents).sort().join(',') : ''
  useEffect(() => {
    const inst = instRef.current
    if (!inst || !eventKey || inst.isDisposed?.()) return undefined
    const names = eventKey.split(',').filter(Boolean)
    const handlers = names.map((name) => {
      const fn = (...args) => eventsRef.current?.[name]?.(...args)
      inst.on(name, fn)
      return [name, fn]
    })
    return () => {
      if (inst.isDisposed?.()) return
      for (const [name, fn] of handlers) inst.off(name, fn)
    }
  }, [echarts, eventKey, resolvedTheme])

  return <div ref={domRef} className={className} style={style} />
})

export default memo(EChartsBox)
