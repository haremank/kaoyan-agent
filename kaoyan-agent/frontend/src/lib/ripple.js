// 局部可控指针波纹特效（仅用于明确声明 overflow:hidden + position:relative 的按钮容器）
export function triggerRipple(e) {
  if (typeof window === 'undefined') return
  if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return
  const host = e?.currentTarget
  if (!host || host.disabled) return
  const rect = host.getBoundingClientRect()
  if (!rect.width || !rect.height) return
  const size = Math.max(rect.width, rect.height) * 1.85
  const hasPointer = typeof e.clientX === 'number' && (e.clientX !== 0 || e.clientY !== 0)
  const x = (hasPointer ? e.clientX - rect.left : rect.width / 2) - size / 2
  const y = (hasPointer ? e.clientY - rect.top : rect.height / 2) - size / 2

  const wave = document.createElement('span')
  wave.className = 'ky-ripple-wave'
  wave.style.width = `${size}px`
  wave.style.height = `${size}px`
  wave.style.left = `${x}px`
  wave.style.top = `${y}px`
  // 清理残留波纹避免快速连点累积 DOM
  const old = host.querySelectorAll('.ky-ripple-wave')
  if (old.length > 2) old[0].remove()
  host.appendChild(wave)
  wave.addEventListener('animationend', () => wave.remove(), { once: true })
  setTimeout(() => { if (wave.isConnected) wave.remove() }, 420)
}
