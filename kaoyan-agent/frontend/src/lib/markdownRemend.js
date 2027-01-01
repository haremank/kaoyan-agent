// Lightweight `remend`-style trailing-block completer for streaming Markdown.
// Intentionally implemented as a tiny pure function to avoid pulling Streamdown/Tailwind v4 into AntD 5.
export function completeStreamingMarkdown(md) {
  if (!md || typeof md !== 'string') return md || ''
  let out = md

  // 1) Close unclosed fenced code block (``` or ~~~)
  const lines = out.split('\n')
  let inFence = false
  let fenceMarker = ''
  for (const ln of lines) {
    const m = /^ {0,3}(`{3,}|~{3,})/.exec(ln)
    if (!m) continue
    if (!inFence) {
      inFence = true
      fenceMarker = m[1]
    } else if (m[1][0] === fenceMarker[0] && m[1].length >= fenceMarker.length && ln.slice(m[0].length).trim() === '') {
      inFence = false
      fenceMarker = ''
    }
  }
  if (inFence) {
    return `${out}\n${fenceMarker}`
  }

  // 2) Only inspect the trailing segment after the last blank line for inline markers.
  const tailIdx = out.lastIndexOf('\n\n')
  const head = tailIdx >= 0 ? out.slice(0, tailIdx + 2) : ''
  let tail = tailIdx >= 0 ? out.slice(tailIdx + 2) : out

  // Unclosed inline code backtick (single `)
  const ticks = (tail.match(/`/g) || []).length
  if (ticks % 2 === 1) tail += '`'

  // Unclosed bold **
  const bolds = (tail.match(/\*\*/g) || []).length
  if (bolds % 2 === 1) tail += '**'

  // Unclosed markdown link destination [label](https://...
  if (/\[[^\]\n]+\]\([^\s)]*$/.test(tail)) {
    tail += ')'
  }

  return head + tail
}
