import React, { useMemo, useRef, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { message } from 'antd'
import { Copy, Check } from 'lucide-react'
import { citeSup } from './MessageActions'
import { completeStreamingMarkdown } from '../lib/markdownRemend'

function _nodeText(node) {
  if (node == null || typeof node === 'boolean') return ''
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (Array.isArray(node)) return node.map(_nodeText).join('')
  if (node.props && node.props.children !== undefined) return _nodeText(node.props.children)
  return ''
}

const LEAD_HEAD_RX = /^(结论：|综合判断：|综合来看：)/
const FOOTNOTE_HEAD_RX = /^(口径提示：|（口径说明：|[①②③④⑤⑥⑦⑧⑨⑩])/
const NUM_CELL_RX = /^[+\-\u2212]?\d+(\.\d+)?([–~-]\d+(\.\d+)?)?\s*(分|人|%)?(\s*[（(][^）)]*[）)])?$/
const NUM_HEAD_RX = /^(院线|国家线|超线|总分|分数|名额|同比|变化|复录比|报录比|招生)/
const VISUAL_MINUS = '\u2212'

// Strip trailing Chinese punctuation / unmatched brackets swallowed by GFM autolink
const TRAILING_PUNCT_RX = /[.,;:!?'"]+$/
const CJK_OR_FULLWIDTH_RX = /[\u2014-\u2026\u3000-\u303F\uFF00-\uFFEF\u4E00-\u9FFF]/

function splitCleanUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== 'string') return { clean: '', trailing: '' }
  let url = rawUrl
  let trailing = ''
  const cjkIdx = url.search(CJK_OR_FULLWIDTH_RX)
  if (cjkIdx !== -1) {
    trailing = url.slice(cjkIdx) + trailing
    url = url.slice(0, cjkIdx)
  }
  while (url.length > 0) {
    const pm = TRAILING_PUNCT_RX.exec(url)
    if (pm) {
      trailing = pm[0] + trailing
      url = url.slice(0, -pm[0].length)
      continue
    }
    const last = url[url.length - 1]
    if (last === ')') {
      const opens = (url.match(/\(/g) || []).length
      const closes = (url.match(/\)/g) || []).length
      if (closes > opens) {
        trailing = ')' + trailing
        url = url.slice(0, -1)
        continue
      }
    }
    if (last === ']') {
      const opens = (url.match(/\[/g) || []).length
      const closes = (url.match(/\]/g) || []).length
      if (closes > opens) {
        trailing = ']' + trailing
        url = url.slice(0, -1)
        continue
      }
    }
    break
  }
  return { clean: url, trailing }
}

function sanitizeHref(href) {
  if (!href || typeof href !== 'string') return undefined
  const trimmed = href.trim()
  if (!trimmed || trimmed.startsWith('//')) return undefined
  if (trimmed.startsWith('#') || trimmed.startsWith('/')) return trimmed
  if (!/^https?:\/\//i.test(trimmed)) return undefined
  const { clean } = splitCleanUrl(trimmed)
  return /^https?:\/\/[^\s]+$/i.test(clean) ? clean : undefined
}

// Wrap bare URLs in CommonMark `<url>` strictly outside fenced/inline code blocks
// (including UNCLOSED trailing fences during streaming so URLs inside fences are never mangled!).
const BARE_URL_RX = /https?:\/\/[^\s<>"'`]+/gi
function normalizeMarkdownLinks(md) {
  if (!md || typeof md !== 'string' || !md.includes('http')) return md || ''
  // Scan line-by-line for fence state so unclosed trailing ``` blocks stay protected!
  const lines = md.split('\n')
  const out = []
  let inFence = false
  let fenceChar = ''
  let fenceLen = 0
  for (const ln of lines) {
    const fm = /^ {0,3}(`{3,}|~{3,})/.exec(ln)
    if (fm) {
      const ch = fm[1][0]
      const len = fm[1].length
      if (!inFence) {
        inFence = true
        fenceChar = ch
        fenceLen = len
      } else if (ch === fenceChar && len >= fenceLen && ln.slice(fm[0].length).trim() === '') {
        inFence = false
        fenceChar = ''
        fenceLen = 0
      }
      out.push(ln)
      continue
    }
    if (inFence) {
      out.push(ln)
      continue
    }
    // Outside fences: preserve inline code spans `...`
    const inlineParts = ln.split(/(`[^`\n]+`)/g)
    out.push(
      inlineParts.map((seg, idx) => {
        if (idx % 2 === 1) return seg
        return seg.replace(BARE_URL_RX, (match, offset, full) => {
          const prev2 = offset >= 2 ? full.slice(offset - 2, offset) : ''
          const prev1 = offset >= 1 ? full[offset - 1] : ''
          if (prev2 === '](' || prev1 === '<' || prev1 === '"' || prev1 === "'") {
            const { clean, trailing } = splitCleanUrl(match)
            return clean ? `${clean}${trailing}` : match
          }
          const { clean, trailing } = splitCleanUrl(match)
          if (!clean || !/^https?:\/\/[^/\s]+/i.test(clean)) return match
          return `<${clean}>${trailing}`
        })
      }).join('')
    )
  }
  return out.join('\n')
}

function _isNumCell(children) {
  const t = _nodeText(children).trim()
  return NUM_CELL_RX.test(t) || /^[+-\u2212]\d+(\.\d+)?$/.test(t)
}

function _isNumHead(children) {
  return NUM_HEAD_RX.test(_nodeText(children).trim())
}

function cleanCopyCellText(cell) {
  const explicit = cell.getAttribute?.('data-copy-value')
  let raw = explicit != null ? explicit : (() => {
    const clone = cell.cloneNode(true)
    clone.querySelectorAll?.('[data-copy-ignore="true"], .ky-citsup').forEach((n) => n.remove())
    return clone.textContent || ''
  })()
  raw = raw.replaceAll(VISUAL_MINUS, '-').replace(/\s+/g, ' ').trim()
  if (/^[=+\-@\t\r]/.test(raw) && !/^[+-]?\d+(\.\d+)?%?$/.test(raw)) {
    raw = `'${raw}`
  }
  return raw
}

function KyTable({ children }) {
  const tableRef = useRef(null)
  const [copied, setCopied] = useState(false)
  const [rowCount, setRowCount] = useState(null)

  const measureRows = (node) => {
    tableRef.current = node
    if (!node) return
    const n = node.querySelectorAll('tbody tr').length
    setRowCount(n)
  }

  const copyTableAsTSV = async () => {
    const el = tableRef.current
    if (!el) return
    const rows = Array.from(el.querySelectorAll('tr')).map((tr) =>
      Array.from(tr.querySelectorAll('th,td'))
        .map((c) => cleanCopyCellText(c).replace(/\t/g, ' '))
        .join('\t')
    )
    try {
      await navigator.clipboard.writeText(rows.join('\n'))
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      message.error('复制表格失败，请手动选中复制（可能受浏览器剪贴板权限限制）')
    }
  }

  return (
    <div className="ky-table-wrap">
      <div className="ky-table-bar">
        <span className="ky-table-caption">
          {rowCount != null ? `核验数据明细（${rowCount} 行）` : '核验数据明细'}
        </span>
        <button type="button" className={`ky-table-copy ${copied ? 'ky-act-ok' : ''}`} onClick={copyTableAsTSV}>
          {copied ? <><Check size={13} className="ky-ic" /><span>已复制 TSV</span></> : <><Copy size={13} className="ky-ic" /><span>复制表格</span></>}
        </button>
      </div>
      <div className="ky-table-scroll"><table ref={measureRows}>{children}</table></div>
    </div>
  )
}

const KyCodeBlock = React.memo(function KyCodeBlock({ children }) {
  const preRef = useRef(null)
  const [copied, setCopied] = useState(false)
  const child = React.Children.toArray(children)[0]
  const cls = String(child?.props?.className || '')
  const m = /language-([A-Za-z0-9_-]+)/.exec(cls)
  const lang = m ? m[1] : 'text'
  const copyCode = async () => {
    const txt = preRef.current?.textContent || ''
    if (!txt) return
    try {
      await navigator.clipboard.writeText(txt)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      message.error('复制代码失败，请手动选中复制')
    }
  }
  return (
    <div className="ky-code-wrap">
      <div className="ky-code-bar">
        <span className="ky-code-lang">{lang}</span>
        <button type="button" className={`ky-code-copy ${copied ? 'ky-act-ok' : ''}`} onClick={copyCode}>
          {copied ? <><Check size={12} className="ky-ic" /><span>已复制</span></> : <><Copy size={12} className="ky-ic" /><span>复制代码</span></>}
        </button>
      </div>
      <pre ref={preRef}>{children}</pre>
    </div>
  )
})

const MD_COMPONENTS = {
  a({ href, children, ...rest }) {
    const clean = sanitizeHref(href)
    if (!clean) return <span>{children}</span>
    const isExt = /^https?:\/\//i.test(clean)
    return (
      <a
        href={clean}
        target={isExt ? '_blank' : undefined}
        rel={isExt ? 'noreferrer noopener' : undefined}
        {...rest}
      >
        {children}
      </a>
    )
  },
  p({ children }) {
    const txt = _nodeText(children).trim()
    // Avoid false lead-card trigger on mid-paragraph mentions of '院线尚未公布'
    if (LEAD_HEAD_RX.test(txt)) {
      return <div className="ky-lead-card">{children}</div>
    }
    if (FOOTNOTE_HEAD_RX.test(txt)) {
      return <div className="ky-footnote-box">{children}</div>
    }
    return <p>{children}</p>
  },
  pre: KyCodeBlock,
  table: KyTable,
  td({ children }) {
    const raw = _nodeText(children).trim().replaceAll(VISUAL_MINUS, '-')
    const isNum = _isNumCell(children)
    return (
      <td
        data-num={isNum ? 'true' : undefined}
        data-copy-value={raw || undefined}
      >
        {children}
      </td>
    )
  },
  th({ children }) {
    return <th data-num={_isNumHead(children) ? 'true' : undefined}>{children}</th>
  },
}
const MD_PLUGINS = [remarkGfm, citeSup]

// Block splitter WITHOUT the 400-char cliff (prevents full unmount/remount as streaming crosses 400 chars).
// Isolates footnote blocks instead of degrading the entire message to O(N^2) re-parsing.
function splitMarkdownBlocks(md) {
  if (!md || typeof md !== 'string') return ['…']
  const norm = md.includes('\r') ? md.replace(/\r\n?/g, '\n') : md
  if (!norm.includes('\n\n')) return [norm]
  // Only fall back when classic reference-style link definitions `[id]: url` exist.
  if (/^\[[^\]]+\]:\s/m.test(norm)) return [norm]

  const lines = norm.split('\n')
  const blocks = []
  let buf = []
  let inFence = false
  let fenceChar = ''
  let fenceLen = 0
  const isListOrIndent = (s) => /^(?: {2,}|\t|[-*+]\s|\d+[.)]\s)/.test(s)
  for (let i = 0; i < lines.length; i++) {
    const ln = lines[i]
    const fm = /^ {0,3}(`{3,}|~{3,})/.exec(ln)
    if (fm) {
      const ch = fm[1][0]
      const len = fm[1].length
      if (!inFence) {
        inFence = true
        fenceChar = ch
        fenceLen = len
      } else if (ch === fenceChar && len >= fenceLen && ln.slice(fm[0].length).trim() === '') {
        inFence = false
        fenceChar = ''
        fenceLen = 0
      }
    }
    if (!inFence && ln.trim() === '' && buf.length > 0) {
      const next = lines[i + 1] ?? ''
      if (isListOrIndent(next)) {
        buf.push(ln)
        continue
      }
      blocks.push(buf.join('\n'))
      buf = []
      continue
    }
    buf.push(ln)
  }
  if (buf.length > 0) blocks.push(buf.join('\n'))
  return blocks.length ? blocks : [norm]
}

const MarkdownChunk = React.memo(function MarkdownChunk({ text }) {
  const normalized = useMemo(() => normalizeMarkdownLinks(text), [text])
  return <Markdown remarkPlugins={MD_PLUGINS} components={MD_COMPONENTS}>{normalized}</Markdown>
})

const MarkdownBlock = React.memo(function MarkdownBlock({ text, isStreaming = false }) {
  const src = text || '…'
  const blocks = useMemo(() => splitMarkdownBlocks(src), [src])
  const lastIdx = blocks.length - 1
  return (
    <>
      {blocks.map((blk, idx) => {
        const rendered = (isStreaming && idx === lastIdx) ? completeStreamingMarkdown(blk) : blk
        return <MarkdownChunk key={idx} text={rendered} />
      })}
    </>
  )
})

export {
  MarkdownBlock,
  MD_PLUGINS,
  cleanCopyCellText,
  normalizeMarkdownLinks,
  sanitizeHref,
  splitCleanUrl,
  splitMarkdownBlocks,
}
export default MarkdownBlock
