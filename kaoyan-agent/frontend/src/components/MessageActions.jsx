// R50 + R52: 消息操作条与引用角标（矢量图标 + 复制/分享状态动效反馈）。
import React, { useState } from 'react'
import { message } from 'antd'
import { Copy, Check, RotateCw, ThumbsUp, ThumbsDown, Volume2, VolumeX, Share2 } from 'lucide-react'
import { ky } from '../lib/client'
import { getThreadId } from '../lib/session'

function citeSup() {
  const RX = /\[(\d{1,2})\]/
  const walk = (node) => {
    if (node.type === "text") {
      if (!RX.test(node.value)) return null
      const parts = node.value.split(/(\[\d{1,2}\])/)
      return parts.map(v => {
        const mm = /^\[(\d{1,2})\]$/.exec(v)
        if (!mm) return { type: "text", value: v }
        const props = {
          type: "button",
          className: ["ky-citsup"],
          "data-cite-idx": mm[1],
          "data-copy-ignore": "true",
          ariaLabel: `查看第 ${mm[1]} 条来源`,
        }
        return {
          type: "element",
          tagName: "button",
          properties: props,
          data: { hName: "button", hProperties: props },
          children: [{ type: "text", value: mm[1] }],
        }
      }).filter(Boolean)
    }
    if (node.children && node.type !== "link") {
      const next = []
      for (const c of node.children) {
        const r = walk(c)
        if (r === null) next.push(c)
        else next.push(...r)
      }
      node.children = next
    }
    return null
  }
  return (tree) => { walk(tree) }
}

const DOWN_REASONS = [
  { key: 'data_error', label: '数据有误' },
  { key: 'missing_data', label: '缺目标校' },
  { key: 'citation_bad', label: '引用不对' },
  { key: 'other', label: '答非所问' },
]

function MsgActions({ m, onRegen }) {
  const [fb, setFb] = useState(null)
  const [downOpen, setDownOpen] = useState(false)
  const [downReason, setDownReason] = useState('')
  const [copied, setCopied] = useState(false)
  const [shared, setShared] = useState(false)
  const [speaking, setSpeaking] = useState(false)

  const send = async (rating, fbType = 'other', comment = '') => {
    setFb(rating)
    if (rating === -1 && !comment && fbType === 'other' && !downOpen) {
      setDownOpen(true)
    } else if (rating === 1) {
      setDownOpen(false)
      setDownReason('')
    }
    try {
      await ky('/api/feedback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({
          thread_id: getThreadId() || '', rating: String(rating),
          fb_type: fbType, comment,
          answer_head: (m.text || '').slice(0, 100) }).toString(),
      })
    } catch { /* 静默失败 */ }
  }
  const pickDownReason = async (item) => {
    setDownReason(item.key)
    setDownOpen(false)
    await send(-1, item.key, item.label)
    message.success('感谢反馈，已记录待核查')
  }
  const copyMd = async () => {
    try {
      await navigator.clipboard.writeText(m.text || '')
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch { /* 忽略 */ }
  }
  const speak = () => {
    if (typeof window === 'undefined' || !('speechSynthesis' in window) || typeof SpeechSynthesisUtterance === 'undefined') {
      return
    }
    if (window._kySpeaking) {
      window.speechSynthesis.cancel()
      window._kySpeaking = false
      setSpeaking(false)
      return
    }
    const u = new SpeechSynthesisUtterance((m.text || '').slice(0, 600))
    u.lang = 'zh-CN'
    const doneSpeak = () => { window._kySpeaking = false; setSpeaking(false) }
    u.onend = doneSpeak
    u.onerror = doneSpeak
    window._kySpeaking = true
    setSpeaking(true)
    window.speechSynthesis.speak(u)
  }
  const share = async () => {
    const body = new URLSearchParams({
      payload: JSON.stringify({ messages: [{ role: 'assistant', text: m.text,
        citations: m.citations, webimgs: m.webimgs, charts: m.charts }] }),
    }).toString()
    try {
      const r = await ky('/api/share', { method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body })
      const j = await r.json().catch(() => ({}))
      if (!r.ok) {
        message.warning(j?.detail || (r.status === 403 ? '游客暂不支持公开分享，请登录后使用' : `分享失败（${r.status}）`))
        return
      }
      if (j.url) {
        const fullUrl = location.origin + j.url
        try {
          await navigator.clipboard.writeText(fullUrl)
          setShared(true)
          setTimeout(() => setShared(false), 1600)
        } catch {
          message.info(`分享链接已生成：${fullUrl}`)
        }
      }
    } catch {
      message.error('分享请求失败，请稍后重试')
    }
  }
  return (
    <div className="ky-msg-actions">
      <button type="button" className={copied ? 'ky-act-ok' : ''} title="复制全文" aria-label="复制全文" onClick={copyMd}>
        {copied ? <><Check size={14} className="ky-ic" /><span>已复制</span></> : <Copy size={14} className="ky-ic" />}
      </button>
      {onRegen && m.q && (
        <button type="button" title="重新生成" aria-label="重新生成" onClick={() => onRegen(m.q)}>
          <RotateCw size={14} className="ky-ic" />
        </button>
      )}
      <button type="button" className={fb === 1 ? 'ky-fb-on' : ''} title="有用" aria-label="有用" onClick={() => send(1)}>
        <ThumbsUp size={14} className="ky-ic" />
      </button>
      <button type="button" className={fb === -1 ? 'ky-fb-on' : ''} title="待改进" aria-label="待改进" onClick={() => send(-1)}>
        <ThumbsDown size={14} className="ky-ic" />
      </button>
      <button type="button" className={speaking ? 'ky-fb-on' : ''} title={speaking ? '停止朗读' : '朗读'} aria-label={speaking ? '停止朗读' : '朗读'} onClick={speak}>
        {speaking ? <VolumeX size={14} className="ky-ic" /> : <Volume2 size={14} className="ky-ic" />}
      </button>
      <button type="button" className={shared ? 'ky-act-ok' : ''} title="分享（复制只读链接）" aria-label="分享" onClick={share}>
        {shared ? <><Check size={14} className="ky-ic" /><span>已复制链接</span></> : <Share2 size={14} className="ky-ic" />}
      </button>
      {downOpen && (
        <div className="ky-fb-reasons" style={{ display: 'inline-flex', gap: 6, marginLeft: 6, flexWrap: 'wrap' }}>
          {DOWN_REASONS.map((it) => (
            <button
              key={it.key}
              type="button"
              className={downReason === it.key ? 'ky-fb-on' : ''}
              style={{ fontSize: 12, padding: '2px 8px', borderRadius: 999, border: '1px solid var(--ky-border, #ddd)' }}
              onClick={() => pickDownReason(it)}
            >
              {it.label}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

export { citeSup }
export default React.memo(MsgActions)
