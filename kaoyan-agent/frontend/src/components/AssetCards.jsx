import React, { useEffect, useMemo, useRef, useState } from 'react'
import { FileText, Copy, Download } from 'lucide-react'
import { ky } from '../lib/client'

// ---------- C1（PLAN-W5-REMAINING-20261130-01）：W5d 资产卡 ----------
// 消息体里的 [asset:a:<32hex> <摘要>] 标记（graph.school_recommend_node 落
// assets 后注入）渲染为可展开卡片：查看 / 复制 / 下载。
// 安全审计硬卡点（W5f S2）：禁 innerHTML / dangerouslySetInnerHTML——
// text/* 内容经 ref 以 **textContent** 写入；image/* 走带凭证 fetch 换
// blob URL 后 <img src>（同 AttachImg 先例，服务端强制 attachment 头，
// 直链 src 渲染不了）；404/过期/网络失败一律显示「资产不可用或已过期」。
function parseAssetMarkers(text) {
  const rx = /\[asset:(a:[0-9a-f]{32}) ([^\]\n]{1,200})\]/g
  const out = []
  for (const m of String(text || '').matchAll(rx)) out.push({ id: m[1], summary: m[2] })
  return out
}

function stripAssetMarkers(text) {
  return String(text || '').replace(/\[asset:(a:[0-9a-f]{32}) ([^\]\n]{1,200})\]/g, '')
}

const AssetCard = React.memo(function AssetCard({ aid, summary }) {
  const [open, setOpen] = useState(false)
  const [state, setState] = useState('idle')     // idle | loading | ready | error
  const [imgUrl, setImgUrl] = useState(null)    // image/* 资产的 blob URL
  const preRef = useRef(null)
  const blobRef = useRef(null)
  const contentRef = useRef('')
  const mimeRef = useRef('text/markdown')

  useEffect(() => () => { if (blobRef.current) URL.revokeObjectURL(blobRef.current) }, [])
  // 安全卡点：text/* 一律 textContent（不在 JSX children 里拼 HTML）
  useEffect(() => {
    if (open && state === 'ready' && preRef.current) {
      preRef.current.textContent = contentRef.current
    }
  }, [open, state])

  const load = async () => {
    setState('loading')
    try {
      const r = await ky('/api/assets/' + aid)
      if (!r.ok) { setState('error'); return }
      const mime = String(r.headers.get('content-type') || '').split(';')[0].trim()
      mimeRef.current = mime || 'application/octet-stream'
      if (mimeRef.current.startsWith('image/')) {
        const b = await r.blob()
        if (blobRef.current) URL.revokeObjectURL(blobRef.current)
        blobRef.current = URL.createObjectURL(b)
        setImgUrl(blobRef.current)
      } else {
        contentRef.current = await r.text()
      }
      setState('ready')
    } catch { setState('error') }
  }
  const toggle = () => {
    const n = !open
    setOpen(n)
    if (n && state === 'idle') load()
  }
  const copy = async () => {
    try { await navigator.clipboard.writeText(contentRef.current) } catch { /* 静默失败 */ }
  }
  const download = () => {
    try {
      const src = blobRef.current || new Blob([contentRef.current], { type: mimeRef.current })
      const u = URL.createObjectURL(src)
      const a = document.createElement('a')
      a.href = u
      const ext = mimeRef.current.startsWith('image/')
        ? (mimeRef.current.split('/')[1] || 'bin').replace('jpeg', 'jpg')
        : (mimeRef.current.includes('markdown') ? 'md'
          : mimeRef.current.includes('json') ? 'json'
          : mimeRef.current.includes('plain') ? 'txt' : 'bin')
      a.download = (summary || aid.replace(/[^a-z0-9]/gi, '_')).slice(0, 40)
        .replace(/[\\/:*?"<>|\s]+/g, '_') + '.' + ext
      document.body.appendChild(a)
      a.click()
      a.remove()
      if (!blobRef.current) URL.revokeObjectURL(u)
    } catch { /* 静默失败 */ }
  }

  return (
    <div className="ky-asset" data-testid="asset-card">
      <div className="ky-asset-head">
        <FileText size={14} className="ky-ic" />
        <span className="ky-asset-title">{summary || '生成的资产'}</span>
        <button type="button" className="ky-asset-toggle" aria-expanded={open}
                onClick={toggle}>{open ? '收起' : '查看'}</button>
      </div>
      {open && (state === 'loading'
        ? <div className="ky-asset-empty">加载中…</div>
        : state === 'error'
          ? <div className="ky-asset-empty">资产不可用或已过期</div>
          : state === 'ready' && (
            imgUrl
              ? <div className="ky-asset-body">
                  <img className="ky-asset-img" src={imgUrl} alt={summary || '资产图片'} />
                </div>
              : <div className="ky-asset-body">
                  <pre ref={preRef} className="ky-asset-pre" />
                  <div className="ky-asset-bar">
                    <button type="button" className="ky-asset-btn" onClick={copy}>
                      <Copy size={12} className="ky-ic" /><span>复制</span>
                    </button>
                    <button type="button" className="ky-asset-btn" onClick={download}>
                      <Download size={12} className="ky-ic" /><span>下载</span>
                    </button>
                  </div>
                </div>))}
    </div>
  )
})

function AssetCards({ text }) {
  const assets = useMemo(() => parseAssetMarkers(text), [text])
  if (!assets.length) return null
  return (
    <div className="ky-assets" data-testid="asset-cards">
      {assets.map((a) => <AssetCard key={a.id} aid={a.id} summary={a.summary} />)}
    </div>
  )
}

export { AssetCards, AssetCard, parseAssetMarkers, stripAssetMarkers }
export default AssetCards
