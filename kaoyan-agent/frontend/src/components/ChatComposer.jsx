import React, { useState } from 'react'
import { Input, Popover } from 'antd'
import { ArrowUp, Paperclip, Square, X } from 'lucide-react'
import { triggerRipple } from '../lib/ripple'
import EffortSlider from './EffortSlider'

const ChatComposer = React.memo(function ChatComposer({
  input,
  setInput,
  img,
  dropImg,
  fileRef,
  attach,
  onPaste,
  onDrop,
  effort,
  updateEffort,
  loading,
  isMobile,
  ask,
  stopAsk,
}) {
  const [dragOver, setDragOver] = useState(false)
  const canSend = Boolean(input.trim() || img)

  return (
    <div
      className={`ky-composer ${dragOver ? 'is-dragover' : ''}`}
      onPaste={onPaste}
      onDragEnter={(e) => { e.preventDefault(); setDragOver(true) }}
      onDragOver={(e) => { e.preventDefault(); if (!dragOver) setDragOver(true) }}
      onDragLeave={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget)) setDragOver(false)
      }}
      onDrop={(e) => { setDragOver(false); onDrop(e) }}
    >
      <input
        ref={fileRef}
        type="file"
        accept="image/*"
        className="ky-file-hidden"
        onChange={(e) => { attach(e.target.files?.[0]); e.target.value = '' }}
      />
      <div className="ky-composer-card">
        {dragOver && (
          <div className="ky-drop-hint" aria-hidden="true">松开鼠标即可附加分数线或简章截图</div>
        )}
        {img && (
          <div className="ky-attach-strip">
            <div className="ky-attach-thumb-wrap">
              <img src={img.url} alt="待发图片" />
              <button type="button" className="ky-attach-del" title="移除图片" aria-label="移除图片" onClick={dropImg}>
                <X size={12} className="ky-ic" />
              </button>
            </div>
            <span className="ky-attach-meta">{img.w}×{img.h} · 已压缩</span>
          </div>
        )}
        <div className="ky-composer-toolbar">
          <div className="ky-composer-tools-left">
            <button
              type="button"
              className="ky-tool-icon-btn"
              title="发送图片"
              aria-label="发送图片"
              onClick={() => fileRef.current?.click()}
            >
              <Paperclip size={16} className="ky-ic" />
            </button>
          </div>
          <div className="ky-composer-body">
            <Input.TextArea
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                const ne = e.nativeEvent || {}
                if (e.key === 'Enter' && !e.shiftKey && !ne.isComposing && ne.keyCode !== 229) {
                  e.preventDefault()
                  ask()
                }
              }}
              autoSize={{ minRows: 1, maxRows: 6 }}
              variant="borderless"
              enterKeyHint="send"
              className="ky-composer-textarea"
              placeholder={
                img
                  ? '补充提问，或直接发送识别图片…'
                  : isMobile
                    ? '问点考研数据，或贴分数截图'
                    : '问点考研数据，或拖入 / 粘贴分数线与简章截图'
              }
            />
          </div>
          <div className="ky-composer-tools-right">
            <Popover
              trigger="click"
              placement="topRight"
              overlayClassName="ky-effort-pop"
              arrow={false}
              content={
                <div className="ky-params ky-params-slider">
                  <EffortSlider value={effort} onChange={updateEffort} compact />
                </div>
              }
            >
              <button
                type="button"
                className="ky-effort-trigger ky-params-chip"
                data-testid="effort-chip"
                data-level={effort}
                onMouseDown={(e) => e.preventDefault()}
                title="思考强度"
                aria-label="思考强度设置"
              >
                <span className="ky-effort-dot" data-level={effort} aria-hidden="true" />
                <span className="ky-chip-text">{effort}</span>
              </button>
            </Popover>
            {loading ? (
              <button
                type="button"
                onClick={(e) => { triggerRipple(e); stopAsk() }}
                className="ky-send-circle is-stop ky-ripple-host"
                title="停止生成"
                aria-label="停止生成"
              >
                <Square size={12} fill="currentColor" className="ky-ic" />
              </button>
            ) : (
              <button
                type="button"
                disabled={!canSend}
                onClick={(e) => { triggerRipple(e); ask() }}
                className="ky-send-circle ky-ripple-host"
                title="发送"
                aria-label="发送"
              >
                <ArrowUp size={16} strokeWidth={2.2} className="ky-ic" />
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  )
})

export default ChatComposer
