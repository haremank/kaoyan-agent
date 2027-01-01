import React, { lazy, Suspense } from 'react'
import { Button, message } from 'antd'
import { Copy, Pencil, AlertTriangle, Play, Sparkles, ChevronRight } from 'lucide-react'
import { useChatStreamStore } from '../stores/useChatStreamStore'
import { ky } from '../lib/client'
import AttachImg from './AttachImg'
import ThinkingTimeline from './ThinkingTimeline'
import Citations from './Citations'
import WebImages from './WebImages'
import MsgActions from './MessageActions'
import SchoolBriefCard from './SchoolBriefCard'
import ConflictDisclosure from './ConflictDisclosure'
import { MarkdownBlock } from './MarkdownBlock'
import { AssetCards, stripAssetMarkers } from './AssetCards'
import ChartBoards from './ChartBoards'

const ChartCard = lazy(() => import('../Chart.jsx'))
const ChartFallback = () => <div className="ky-chart ky-chart-skel" aria-hidden="true" />

const MessageItem = React.memo(function MessageItem({
  m,
  i,
  dark,
  autoCite,
  loading,
  isEditing,
  editVal,
  setEditIdx,
  setEditVal,
  messagesLength,
  activeThreadId,
  setMessages,
  doAsk,
  doContinue,
  handleFillInput,
  handleFollowupAsk,
  handleRegen,
  askRef,
  setInput,
}) {
  const activeId = useChatStreamStore((s) => s.activeId)
  const isThisStreaming = Boolean(m.live && m._id && activeId === m._id)
  const streamText = useChatStreamStore((s) => (isThisStreaming ? s.text : ''))
  const streamThinking = useChatStreamStore((s) => (isThisStreaming ? s.thinking : ''))
  const displayText = isThisStreaming ? (streamText || m.text) : m.text
  const displayThinking = isThisStreaming ? (streamThinking || m.thinking) : m.thinking

  return (
    <div className={`ky-msg ky-msg-${m.role}`}>
      {m.role === 'assistant' && (
        <>
          <ThinkingTimeline steps={m.steps} thinking={displayThinking} live={m.live} elapsedMs={m.elapsedMs} />
          {m.inherited && (
            <div className="ky-notice">
              已带入上次关注：{[((m.inherited.focus_schools || []).length > 1
                ? m.inherited.focus_schools.join('、') : m.inherited.school),
                (m.inherited.major_codes || []).join(' / '),
                m.inherited.year_from && m.inherited.year_to
                  ? `${m.inherited.year_from}–${m.inherited.year_to}` : '']
                .filter(Boolean).join(' · ')}
            </div>
          )}
          {m.notice && <div className="ky-notice">{m.notice}</div>}
        </>
      )}
      {isEditing ? (
        <div className="ky-editbox">
          <textarea value={editVal} rows={3} autoFocus onChange={(e) => setEditVal(e.target.value)} />
          <div className="ky-editbox-btns">
            <Button size="small" onClick={() => setEditIdx(-1)}>取消</Button>
            <Button
              size="small"
              type="primary"
              disabled={!editVal.trim()}
              onClick={async () => {
                const nextQ = editVal.trim()
                const k = messagesLength - i
                if (activeThreadId) {
                  try {
                    const rr = await ky(`/api/threads/${activeThreadId}/rewind`, {
                      method: 'POST',
                      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                      body: new URLSearchParams({ k: String(k) }).toString(),
                    })
                    if (!rr.ok) {
                      message.error(`回退消息失败（${rr.status}），请重试`)
                      return
                    }
                  } catch {
                    message.error('回退消息失败，请检查网络')
                    return
                  }
                }
                setMessages((ms) => ms.slice(0, i))
                setEditIdx(-1)
                doAsk(nextQ)
              }}
            >
              发送
            </Button>
          </div>
        </div>
      ) : (
        <div className="ky-bubble" data-msgid={m._id ?? `m-${i}`}>
          {(m.images?.length > 0 || m.imageIds?.length > 0) && (
            <div className="ky-msgimgs">
              {(m.imageIds?.length ? [] : (m.images || [])).map((u, k) => (
                <img key={`l${k}`} className="ky-msgimg" src={u} alt="我发的图片" />
              ))}
              {(m.imageIds || []).map((id) => <AttachImg key={id} id={id} />)}
            </div>
          )}
          {m.role === 'assistant' && m.briefCard && !m.live && (
            <SchoolBriefCard card={m.briefCard} onFollowup={handleFillInput} />
          )}
          {m.role === 'assistant' && m.conflict && (
            <ConflictDisclosure conflict={m.conflict} />
          )}
          {m.role === 'assistant'
            ? <MarkdownBlock text={stripAssetMarkers(displayText)} isStreaming={Boolean(m.live)} />
            : m.text}
        </div>
      )}
      {m.role === 'assistant' && <AssetCards text={displayText} />}
      {m.charts?.length > 0 && (
        <>
          <ChartBoards charts={m.charts} onFollowup={!m.live ? handleFillInput : undefined} />
          <Suspense fallback={<ChartFallback />}>
            {m.charts.map((c, ci) => (
              <ChartCard
                key={ci}
                chart={c}
                citations={m.citations}
                msgId={m._id ?? `m-${i}`}
                dark={dark}
                onFollowup={!m.live ? handleFollowupAsk : undefined}
              />
            ))}
          </Suspense>
        </>
      )}
      {m.role === 'assistant' && <WebImages images={m.webimgs} />}
      {m.role === 'assistant' && (
        <Citations citations={m.citations} msgId={m._id ?? `m-${i}`} corrected={m.numericCorrected} defaultOpen={autoCite} />
      )}
      {m.role === 'assistant' && !m.live && (
        (m.completion && m.completion.answer && m.completion.answer !== 'complete') ||
        (typeof m.completion?.citation_coverage === 'number' && m.completion.citation_coverage < 0.85) ||
        (Array.isArray(m.numericUnmatched) && m.numericUnmatched.length > 0)
      ) && (
        <div className="ky-completion-hint" data-testid="completion-hint" role="status" style={{ fontSize: 12, color: 'var(--ky-text-muted, #64748b)', marginTop: 6 }}>
          {m.completion?.answer && m.completion.answer !== 'complete' && (
            <span>{m.completion.state_line || '信息不完整，请结合引用核对'}</span>
          )}
          {typeof m.completion?.citation_coverage === 'number' && m.completion.citation_coverage < 0.85 && (
            <span style={{ marginLeft: m.completion?.answer !== 'complete' ? 8 : 0 }}>
              引用覆盖率 {Math.round(m.completion.citation_coverage * 100)}%
            </span>
          )}
          {Array.isArray(m.numericUnmatched) && m.numericUnmatched.length > 0 && (
            <span style={{ marginLeft: 8 }}>
              含 {m.numericUnmatched.length} 处未溯源数字，请以官方公告为准
            </span>
          )}
        </div>
      )}
      {m.role === 'assistant' && m.stopped && m.canContinue && !m.live && (
        <div className="ky-continue-bar">
          <button type="button" className="ky-continue-btn" onClick={() => { if (!loading) doContinue(m) }}>
            <Play size={13} fill="currentColor" className="ky-ic" />
            <span>继续生成（不重新思考）</span>
          </button>
        </div>
      )}
      {m.role === 'assistant' && displayText && !m.live && (
        <MsgActions m={m} onRegen={m.q ? handleRegen : undefined} />
      )}
      {m.role === 'assistant' && m.suggestions?.length > 0 && !m.live && (
        <section className="ky-suggest-panel" data-testid="suggest-row" aria-label="继续探索推荐追问">
          <div className="ky-suggest-head">
            <Sparkles size={13} className="ky-ic ky-suggest-head-ic" />
            <span className="ky-suggest-label">继续探索</span>
            <span className="ky-suggest-tip">点击直发 · 右侧可先编辑</span>
          </div>
          <div className="ky-suggest-grid">
            {m.suggestions.map((s, si) => {
              const cat = s.category || 'deepen'
              const catLbl = s.label || ({
                verify: '核查', feed: '动态', deepen: '深挖', compare: '对比',
                risk: '风险', strategy: '策略', trend: '趋势', hot: '热问',
              }[cat] || '追问')
              return (
                <div key={si} className={`ky-suggest-card ky-suggest-cat-${cat}`}>
                  <button
                    type="button"
                    className="ky-suggest-main"
                    data-testid="suggest-chip"
                    title="点击直接提问"
                    onClick={() => (askRef.current ? askRef.current(s.text) : setInput(s.text))}
                  >
                    <div className="ky-suggest-meta">
                      <span className={`ky-suggest-badge is-${cat}`}>{catLbl}</span>
                      {s.reason && <span className="ky-suggest-reason">{s.reason}</span>}
                    </div>
                    <span className="ky-suggest-text">{s.text}</span>
                  </button>
                  <div className="ky-suggest-actions">
                    <button
                      type="button"
                      className="ky-suggest-edit"
                      title="填入输入框编辑"
                      aria-label={`填入编辑：${s.text}`}
                      onClick={(e) => { e.stopPropagation(); setInput(s.text) }}
                    >
                      <Pencil size={12} className="ky-ic" />
                    </button>
                    <ChevronRight size={14} className="ky-suggest-arrow" aria-hidden="true" />
                  </div>
                </div>
              )
            })}
          </div>
        </section>
      )}
      {m.role === 'user' && !loading && !isEditing && (
        <div className="ky-msg-actions ky-msg-actions-right">
          <button
            type="button"
            title="复制"
            aria-label="复制"
            onClick={() => navigator.clipboard?.writeText(m.text || '').catch(() => message.error('复制失败'))}
          >
            <Copy size={13} className="ky-ic" />
          </button>
          <button type="button" title="编辑并重新回答" onClick={() => { setEditIdx(i); setEditVal(m.text || '') }}>
            <Pencil size={13} className="ky-ic" /><span>编辑</span>
          </button>
        </div>
      )}
      {m.verify === 'downgraded' && (
        <div className="ky-verify">
          <AlertTriangle size={14} className="ky-ic" style={{ marginRight: 6 }} />
          LLM 通道异常，本次回答来自确定性模板
        </div>
      )}
    </div>
  )
})

const MessageList = React.memo(function MessageList({
  messages,
  dark,
  autoCite,
  loading,
  editIdx,
  editVal,
  setEditIdx,
  setEditVal,
  activeThreadId,
  setMessages,
  doAsk,
  doContinue,
  handleFillInput,
  handleFollowupAsk,
  handleRegen,
  askRef,
  setInput,
}) {
  return (
    <>
      {messages.map((m, i) => (
        <MessageItem
          key={m._id || `i-${i}`}
          m={m}
          i={i}
          dark={dark}
          autoCite={autoCite}
          loading={loading}
          isEditing={editIdx === i}
          editVal={editVal}
          setEditIdx={setEditIdx}
          setEditVal={setEditVal}
          messagesLength={messages.length}
          activeThreadId={activeThreadId}
          setMessages={setMessages}
          doAsk={doAsk}
          doContinue={doContinue}
          handleFillInput={handleFillInput}
          handleFollowupAsk={handleFollowupAsk}
          handleRegen={handleRegen}
          askRef={askRef}
          setInput={setInput}
        />
      ))}
    </>
  )
})

export { MessageItem, MessageList }
export default MessageList
