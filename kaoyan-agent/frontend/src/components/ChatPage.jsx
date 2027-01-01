// R50 + R52 + 2027-01-01 Product Hardening:
// Split into ChatSidebar / ChatComposer / MessageList / ModalHost;
// Zustand transient stream store isolates token deltas to the active message only;
// @tanstack/react-query cancels stale loadThreads search responses;
// safeStorage + passive scroll isAtBottomRef + rAF batching on _doAsk / _doContinue / _attachLiveStream.
import { useCallback, useEffect, useRef, useState } from 'react'
import { Modal, message } from 'antd'
import { useQueryClient } from '@tanstack/react-query'
import { ky, compressImage, registerGuestRenewHandler } from '../lib/client'
import {
  getGuestDeviceId, listLocalThreads, getLocalThread, saveLocalThread,
  deleteLocalThread, reconcileWithCloudThreads, clearGuestDeviceData,
} from '../lib/guestStore'
import { safeStorageGet, safeStorageRemove, safeStorageSet } from '../lib/safeStorage'
import { askStream, cancelAsk, detachAsk, attachStream, continueStream } from '../lib/sse'
import { getThreadId, setThreadId } from '../lib/session'
import { EFFORT_OPTS, FEEDBACK_URL } from '../lib/constants'
import { useIsMobile } from '../hooks/useIsMobile'
import { useChatStreamStore } from '../stores/useChatStreamStore'
import EmptyState from './EmptyState'
import ChatComposer from './ChatComposer'
import ChatSidebar from './ChatSidebar'
import MessageList from './MessageList'
import ModalHost from './ModalHost'
import { MarkdownBlock, MD_PLUGINS } from './MarkdownBlock'

function ChatPage({
  dark, setDark, mobOpen, setMobOpen, sideCollapsed = false, setSideCollapsed,
  apiRef, onTitle, onOpenQuery, onOpenAuth, tier = 'guest', limitsInfo = null,
  onEmptyChange,
}) {
  const queryClient = useQueryClient()
  const [messages, setMessages] = useState([])
  const [input, setInput] = useState('')
  const [loading, setLoading] = useState(false)
  const [activeThreadId, setActiveThreadId] = useState(() => getThreadId() || '')
  const [quota, setQuota] = useState({ open: false, message: '', reverify: false, expired: false })
  const [renewOpen, setRenewOpen] = useState(false)
  const [renewExpired, setRenewExpired] = useState(false)
  const [feedbackOpen, setFeedbackOpen] = useState(false)
  const [surveyOpen, setSurveyOpen] = useState(false)
  const [calendarOpen, setCalendarOpen] = useState(false)
  const [radarState, setRadarState] = useState({ open: false, mode: 'bust', exam408: false, majorPrefix: '', tier: '' })
  const [renameDlg, setRenameDlg] = useState({ open: false, tid: '', value: '' })
  const [surveyClaimed, setSurveyClaimed] = useState(false)
  const [threads, setThreads] = useState([])
  const [kw, setKw] = useState('')
  const [searchOpen, setSearchOpen] = useState(false)
  const [editIdx, setEditIdx] = useState(-1)
  const [editVal, setEditVal] = useState('')
  const [effort, setEffort] = useState(() => {
    const saved = safeStorageGet('ky_effort', '')
    if (saved === 'low' || saved === 'med' || saved === 'high') return saved
    const mapped = saved === 'max' ? 'high' : ((saved === 'mid' || saved === 'medium') ? 'med' : 'low')
    if (saved) safeStorageSet('ky_effort', mapped)
    return mapped
  })
  const [density, setDensity] = useState(() => {
    const d = safeStorageGet('ky_density', '')
    return (d === 'compact' || d === 'comfortable' || d === 'default') ? d : 'default'
  })
  const [autoCite, setAutoCite] = useState(() => safeStorageGet('ky_auto_cite', '') === '1')
  const [authName] = useState(() => safeStorageGet('ky_name', ''))
  const [img, setImg] = useState(null)
  const [panelOpen, setPanelOpen] = useState(false)
  const [sec, setSec] = useState('general')
  const [mDetail, setMDetail] = useState(false)
  const [accountMenuOpen, setAccountMenuOpen] = useState(false)
  const [pwdOpen, setPwdOpen] = useState(false)
  const [emailOpen, setEmailOpen] = useState(false)
  const [mem, setMem] = useState([])
  const [memText, setMemText] = useState('')
  const [memBusy, setMemBusy] = useState(false)

  const isMobile = useIsMobile()
  const renewResolversRef = useRef([])
  const fileRef = useRef(null)
  const endRef = useRef(null)
  const listRef = useRef(null)
  const askRef = useRef(null)
  const searchRef = useRef(null)
  const scrollTimerRef = useRef(0)
  const isAtBottomRef = useRef(true)

  const askGenRef = useRef(0)
  const openGenRef = useRef(0)
  const openAbortRef = useRef(null)
  const abortRef = useRef(null)
  const activeRidRef = useRef('')
  const activeAidRef = useRef('')
  const userStoppedRef = useRef(false)
  const liveStreamsRef = useRef(new Map())
  const messagesRef = useRef(messages)
  const threadsRef = useRef(threads)
  const loadingRef = useRef(loading)
  const activeThreadIdRef = useRef(activeThreadId)

  // Keep refs synchronized in effects (never mutate ref.current during render).
  useEffect(() => { messagesRef.current = messages }, [messages])
  useEffect(() => { threadsRef.current = threads }, [threads])
  useEffect(() => { loadingRef.current = loading }, [loading])
  useEffect(() => { activeThreadIdRef.current = activeThreadId }, [activeThreadId])

  useEffect(() => () => {
    if (scrollTimerRef.current) window.clearTimeout(scrollTimerRef.current)
    useChatStreamStore.getState().stopStream()
  }, [])

  const updateActiveThreadId = useCallback((tid) => {
    const next = tid || ''
    setThreadId(next || null)
    setActiveThreadId(next)
    activeThreadIdRef.current = next
  }, [])

  const openBustRadar = useCallback((opts = {}) => {
    setRadarState({
      open: true,
      mode: opts.mode || 'bust',
      exam408: Boolean(opts.exam408),
      majorPrefix: opts.majorPrefix || '',
      tier: opts.tier || '',
    })
  }, [])

  useEffect(() => {
    onEmptyChange?.(messages.length === 0 && !loading)
  }, [messages.length, loading, onEmptyChange])

  const updateEffort = useCallback((v) => {
    const next = EFFORT_OPTS.some((o) => o.value === v) ? v : 'low'
    setEffort(next)
    safeStorageSet('ky_effort', next)
  }, [])

  useEffect(() => {
    document.documentElement.dataset.density = density
    safeStorageSet('ky_density', density)
  }, [density])

  // Passive scroll listener eliminates synchronous `scrollHeight` forced reflows during streaming.
  useEffect(() => {
    const el = listRef.current
    if (!el) return undefined
    const onScroll = () => {
      isAtBottomRef.current = (el.scrollHeight - el.scrollTop - el.clientHeight) <= 160
    }
    el.addEventListener('scroll', onScroll, { passive: true })
    return () => el.removeEventListener('scroll', onScroll)
  }, [])

  useEffect(() => {
    const el = listRef.current
    if (!el || !isAtBottomRef.current) return undefined
    const rafId = window.requestAnimationFrame(() => {
      if (loading) {
        el.scrollTop = el.scrollHeight
      } else {
        endRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
      }
    })
    return () => window.cancelAnimationFrame(rafId)
  }, [messages, loading])

  const handleFillInput = useCallback((txt) => setInput(txt), [])
  const handleFollowupAsk = useCallback((txt) => {
    if (loadingRef.current) return
    if (askRef.current) askRef.current(txt)
    else setInput(txt)
  }, [])
  const handleRegen = useCallback((q) => {
    if (loadingRef.current) return
    if (q && askRef.current) askRef.current(q)
  }, [])
  const handleCiteClick = useCallback((e) => {
    const t = e.target.closest?.('[data-cite-idx]')
    if (!t) return
    e.preventDefault()
    const idx = t.getAttribute('data-cite-idx') ?? t.dataset.citeIdx
    const bubble = t.closest?.('[data-msgid]')
    const msgId = bubble?.getAttribute('data-msgid') || ''
    window.dispatchEvent(new CustomEvent('ky:cite-focus', {
      detail: { index: Number(idx) - 1, msgId },
    }))
  }, [])

  const upsertLiveThread = useCallback((tid, titleHint, streaming = true) => {
    if (!tid) return
    const title = String(titleHint || '新会话').trim().slice(0, 40) || '新会话'
    const now = new Date().toISOString()
    setThreads((prev) => {
      const idx = prev.findIndex((t) => t.thread_id === tid)
      const base = idx >= 0
        ? { ...prev[idx], updated_at: now, streaming }
        : { thread_id: tid, title, school: null, updated_at: now, streaming }
      const rest = idx >= 0 ? prev.filter((t) => t.thread_id !== tid) : prev
      return [base, ...rest]
    })
    if (!authName) {
      const did = getGuestDeviceId()
      if (did && messagesRef.current.length) {
        saveLocalThread(did, {
          thread_id: tid,
          title,
          messages: messagesRef.current,
          updated_at: now,
          synced: !streaming,
        })
      }
    }
  }, [authName])

  useEffect(() => {
    if (!(mobOpen && isMobile)) return undefined
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    const onKey = (e) => { if (e.key === 'Escape') setMobOpen(false) }
    window.addEventListener('keydown', onKey)
    return () => {
      document.body.style.overflow = prev
      window.removeEventListener('keydown', onKey)
    }
  }, [mobOpen, isMobile, setMobOpen])

  const requestInlineRenew = useCallback((expired = true) => new Promise((resolve) => {
    renewResolversRef.current.push(resolve)
    setRenewExpired(Boolean(expired))
    setRenewOpen(true)
  }), [])

  const resolveInlineRenew = useCallback((ok) => {
    setRenewOpen(false)
    const pending = renewResolversRef.current.splice(0)
    pending.forEach((fn) => fn(Boolean(ok)))
  }, [])

  useEffect(() => {
    if (authName) {
      registerGuestRenewHandler(null)
      return undefined
    }
    registerGuestRenewHandler(() => requestInlineRenew(true))
    return () => registerGuestRenewHandler(null)
  }, [authName, requestInlineRenew])

  // Race-free server search powered by already-installed @tanstack/react-query!
  const loadThreads = useCallback(async (qRaw = '') => {
    const q = String(qRaw || '').trim()
    const did = !authName ? getGuestDeviceId() : ''
    const liveTid = loadingRef.current ? activeThreadIdRef.current : null
    const preserveLive = (list) => {
      const bgIds = new Set(liveStreamsRef.current.keys())
      if (liveTid) bgIds.add(liveTid)
      if (!bgIds.size) return list
      const out = list.map((t) => {
        const bg = liveStreamsRef.current.get(t.thread_id)
        if (bg || t.thread_id === liveTid) {
          return { ...t, streaming: true, active_request_id: t.active_request_id || bg?.requestId || '' }
        }
        return t
      })
      const existingIds = new Set(out.map((t) => t.thread_id))
      const extras = []
      for (const id of bgIds) {
        if (existingIds.has(id)) continue
        const curLive = threadsRef.current.find((t) => t.thread_id === id)
        const bg = liveStreamsRef.current.get(id)
        const fallbackTitle = bg?.q || (id === liveTid ? (messagesRef.current.find((m) => m.role === 'user')?.text || '新会话') : '新会话')
        extras.push({
          ...(curLive || { thread_id: id, title: String(fallbackTitle).slice(0, 40), school: null, updated_at: new Date().toISOString() }),
          streaming: true,
          active_request_id: bg?.requestId || '',
        })
      }
      return extras.length ? [...extras, ...out] : out
    }
    try {
      await queryClient.cancelQueries({ queryKey: ['threads'] })
      const cloud = await queryClient.fetchQuery({
        queryKey: ['threads', q],
        staleTime: 0,
        queryFn: async ({ signal }) => {
          const r = await ky(q ? `/api/threads?q=${encodeURIComponent(q)}` : '/api/threads', { signal })
          if (!r.ok) throw new Error(`HTTP_${r.status}`)
          return (await r.json()).threads || []
        },
      })
      if (did && !q) {
        const merged = await reconcileWithCloudThreads(did, cloud)
        setThreads(preserveLive(merged))
      } else if (did && q) {
        const local = await listLocalThreads(did)
        const ql = q.toLowerCase()
        const unsynced = local.filter((row) => row.synced === false
          && !cloud.some((c) => c.thread_id === row.thread_id)
          && (String(row.title || '').toLowerCase().includes(ql)
              || (row.messages || []).some((m) => String(m.text || '').toLowerCase().includes(ql))))
        setThreads(preserveLive([...unsynced, ...cloud]))
      } else {
        setThreads(preserveLive(cloud))
      }
    } catch {
      /* Preserve existing list / cancelled stale query */
    }
  }, [authName, queryClient])

  useEffect(() => {
    let alive = true
    if (!authName) {
      const did = getGuestDeviceId()
      listLocalThreads(did).then((local) => {
        if (alive && local.length) {
          setThreads((prev) => (prev.length ? prev : local))
        }
      })
    }
    loadThreads('')
    return () => { alive = false }
  }, [authName, loadThreads])

  const kwInit = useRef(false)
  useEffect(() => {
    if (!kwInit.current) { kwInit.current = true; return undefined }
    const t = setTimeout(() => loadThreads(kw.trim()), 300)
    return () => clearTimeout(t)
  }, [kw, loadThreads])

  const discardBlobs = useCallback(() => {
    for (const m of messagesRef.current) {
      for (const u of (m.images || [])) {
        if (typeof u === 'string' && u.startsWith('blob:')) URL.revokeObjectURL(u)
      }
    }
    setImg((prev) => {
      if (prev?.url && prev.url.startsWith('blob:')) URL.revokeObjectURL(prev.url)
      return null
    })
  }, [])

  const cancelInflight = useCallback(() => {
    const prevTid = activeThreadIdRef.current
    const prevRid = activeRidRef.current
    const prevMsgs = messagesRef.current
    const wasLoading = loadingRef.current
    if (prevTid && prevMsgs.length) {
      const firstUser = prevMsgs.find((m) => m.role === 'user')?.text || '新会话'
      if (wasLoading && prevRid) {
        liveStreamsRef.current.set(prevTid, { requestId: prevRid, q: firstUser, startedAt: Date.now() })
        setThreads((prev) => {
          const idx = prev.findIndex((t) => t.thread_id === prevTid)
          if (idx >= 0) {
            return prev.map((t) => (t.thread_id === prevTid
              ? { ...t, streaming: true, active_request_id: prevRid } : t))
          }
          return [{
            thread_id: prevTid, title: firstUser.slice(0, 40), school: null,
            updated_at: new Date().toISOString(), streaming: true, active_request_id: prevRid,
          }, ...prev]
        })
      }
      if (!authName) {
        const did = getGuestDeviceId()
        if (did) {
          saveLocalThread(did, {
            thread_id: prevTid,
            title: firstUser.slice(0, 40),
            messages: prevMsgs,
            updated_at: new Date().toISOString(),
            synced: !wasLoading,
          })
        }
      }
    }
    askGenRef.current += 1
    if (wasLoading && prevRid) detachAsk(prevRid)
    useChatStreamStore.getState().stopStream()
    activeRidRef.current = ''
    activeAidRef.current = ''
    abortRef.current?.abort()
    abortRef.current = null
    setLoading(false)
    loadingRef.current = false
  }, [authName])

  const _attachLiveStream = useCallback(async (tid, requestId, qHint, aid, gen) => {
    const ac = new AbortController()
    abortRef.current = ac
    activeRidRef.current = requestId
    activeAidRef.current = aid
    userStoppedRef.current = false
    loadingRef.current = true
    setLoading(true)
    useChatStreamStore.getState().startStream(aid, '')
    liveStreamsRef.current.set(tid, { requestId, q: qHint || '', startedAt: Date.now() })
    const fresh = () => askGenRef.current === gen && activeThreadIdRef.current === tid
    const patch = (fn) => { if (fresh()) setMessages((ms) => ms.map((x) => (x._id === aid ? { ...x, ...fn(x) } : x))) }
    let tokBuf = ''
    let thinkBuf = ''
    let rafHandle = 0
    const flushBuf = () => {
      if (rafHandle) { window.cancelAnimationFrame(rafHandle); rafHandle = 0 }
      if (!tokBuf && !thinkBuf) return
      const dt = tokBuf
      const dk = thinkBuf
      tokBuf = ''
      thinkBuf = ''
      if (fresh()) useChatStreamStore.getState().appendChunk(dt, dk)
    }
    const schedule = () => { if (!rafHandle) rafHandle = window.requestAnimationFrame(flushBuf) }
    try {
      await attachStream(requestId, {
        onMeta: (m) => {
          if (m.request_id) {
            activeRidRef.current = m.request_id
            patch(() => ({ requestId: m.request_id }))
          }
        },
        onStep: (s) => { flushBuf(); patch((m) => ({ steps: [...(m.steps || []), s] })) },
        onThinking: (t) => { thinkBuf += (t.text || ''); schedule() },
        onToken: (t) => { tokBuf += (t.text || ''); schedule() },
        onNotice: (n) => patch(() => ({ notice: n.text })),
        onQueue: (p) => patch(() => ({ notice: `排队中${p?.position ? `（第 ${p.position} 位）` : ''}，请稍候…` })),
        onChart: (c) => patch((m) => ({ charts: [...(m.charts || []), c] })),
        onWebImg: (im) => patch((m) => ({ webimgs: [...(m.webimgs || []), im] })),
        onCitations: (c) => patch(() => ({ citations: c })),
        onDone: (d) => {
          flushBuf()
          if (!fresh()) return
          const snap = useChatStreamStore.getState()
          const isStopped = !!d.stopped
          patch((m) => ({
            verify: d.verify,
            text: d.final_text ?? (snap.text || m.text),
            thinking: snap.thinking || m.thinking,
            live: false,
            stopped: isStopped,
            numericCorrected: !!d.numeric_corrected,
            numericUnmatched: d.numeric_unmatched || m.numericUnmatched || [],
            completion: d.completion || m.completion,
            canContinue: !!(d.can_continue ?? isStopped),
            requestId: d.request_id || m.requestId,
            facetedCtx: d.faceted_ctx || m.facetedCtx,
            briefCard: d.brief_card || m.briefCard,
            conflict: d.conflict || m.conflict,
            suggestions: d.suggestions || [],
            notice: isStopped
              ? (snap.text || d.final_text ? '已暂停生成，可点击「继续生成」接续输出' : '已停止生成')
              : (m.notice?.startsWith('排队中') ? '' : m.notice),
            elapsedMs: d.elapsed_s ? Math.round(d.elapsed_s * 1000) : m.elapsedMs,
          }))
          useChatStreamStore.getState().stopStream()
          liveStreamsRef.current.delete(tid)
          loadThreads(kw.trim())
        },
      }, { after: 0, signal: ac.signal })
    } catch (e) {
      if (e?.name !== 'AbortError' && fresh()) {
        liveStreamsRef.current.delete(tid)
        useChatStreamStore.getState().stopStream()
      }
    } finally {
      flushBuf()
      if (abortRef.current === ac) abortRef.current = null
      if (fresh()) {
        useChatStreamStore.getState().stopStream()
        activeAidRef.current = ''
        setLoading(false)
        loadingRef.current = false
        liveStreamsRef.current.delete(tid)
        setThreads((prev) => prev.map((t) => (t.thread_id === tid ? { ...t, streaming: false, active_request_id: '' } : t)))
      }
    }
  }, [kw, loadThreads])

  const newChat = useCallback(() => {
    openGenRef.current += 1
    openAbortRef.current?.abort()
    openAbortRef.current = null
    if (scrollTimerRef.current) { window.clearTimeout(scrollTimerRef.current); scrollTimerRef.current = 0 }
    cancelInflight()
    updateActiveThreadId('')
    discardBlobs()
    setMessages([])
  }, [cancelInflight, discardBlobs, updateActiveThreadId])

  const openThread = useCallback(async (tid) => {
    if (!tid) return
    const myOpenGen = ++openGenRef.current
    openAbortRef.current?.abort()
    if (scrollTimerRef.current) { window.clearTimeout(scrollTimerRef.current); scrollTimerRef.current = 0 }
    const fetchAc = new AbortController()
    openAbortRef.current = fetchAc
    cancelInflight()
    discardBlobs()
    updateActiveThreadId(tid)
    const isStale = () => openGenRef.current !== myOpenGen || activeThreadIdRef.current !== tid
    const did = !authName ? getGuestDeviceId() : ''
    let localSnap = null
    if (did) {
      localSnap = await getLocalThread(did, tid)
      if (isStale()) return
      if (localSnap?.messages?.length) {
        setMessages(localSnap.messages.map((m, idx) => ({
          role: m.role, text: m.text || '', steps: [], thinking: '',
          _id: m._id || `l-${tid}-${idx}`,
          charts: m.charts || [], citations: m.citations || [],
          webimgs: m.webimgs || [], imageIds: m.imageIds || [],
          stopped: !!m.stopped, canContinue: !!m.canContinue,
          requestId: m.requestId || '',
        })))
      }
    }
    try {
      const r = await ky(`/api/threads/${tid}`, { signal: fetchAc.signal })
      if (isStale()) return
      if (r.status === 404) {
        if (localSnap?.synced === false && localSnap?.messages?.length) {
          message.info('该会话尚未同步到云端，已为你保留本地草稿')
          return
        }
        if (did) {
          await deleteLocalThread(did, tid)
          setThreads((prev) => prev.filter((t) => t.thread_id !== tid))
        }
        newChat()
        return
      }
      if (!r.ok) {
        if (!localSnap?.messages?.length) setMessages([])
        return
      }
      const data = await r.json()
      if (isStale()) return
      const mapped = (data.messages || []).map((m, idx) => ({
        role: m.role,
        text: m.content,
        steps: [],
        thinking: '',
        _id: m.id ? String(m.id) : `h-${tid}-${idx}`,
        charts: m.charts || [],
        citations: m.citations || [],
        webimgs: m.web_images || [],
        imageIds: m.image_ids || [],
        stopped: !!m.stopped,
        canContinue: !!m.can_continue,
        requestId: m.request_id || '',
        briefCard: m.brief_card || undefined,
        conflict: m.conflict || undefined,
        suggestions: m.suggestions || [],
        numericCorrected: !!m.numeric_corrected,
        numericUnmatched: m.numeric_unmatched || [],
        completion: m.completion || undefined,
        verify: m.verify || undefined,
      }))
      const activeRid = data.active_request_id || ''
      if (data.streaming && activeRid) {
        const lastUserQ = [...mapped].reverse().find((x) => x.role === 'user')?.text || ''
        const aid = `live-${activeRid}`
        setMessages([
          ...mapped,
          {
            role: 'assistant', text: '', steps: [], thinking: '', charts: [], citations: [], webimgs: [],
            q: lastUserQ, _id: aid, live: true, stopped: false, canContinue: false,
            requestId: activeRid, _t0: performance.now(),
          },
        ])
        const gen = ++askGenRef.current
        _attachLiveStream(tid, activeRid, lastUserQ, aid, gen)
        return
      }
      liveStreamsRef.current.delete(tid)
      setThreads((prev) => prev.map((t) => (t.thread_id === tid ? { ...t, streaming: false, active_request_id: '' } : t)))
      setMessages(mapped)
      if (did) await saveLocalThread(did, { thread_id: tid, messages: mapped, synced: true })
    } catch (e) {
      if (e?.name === 'AbortError' || isStale()) return
      if (!localSnap?.messages?.length) setMessages([])
    }
    scrollTimerRef.current = window.setTimeout(() => {
      if (isStale()) return
      const answers = document.querySelectorAll('.ky-msg-assistant')
      const last = answers[answers.length - 1]
      const target = last?.querySelector('table') || last
      target?.scrollIntoView({ block: 'start' })
    }, 180)
  }, [_attachLiveStream, authName, cancelInflight, discardBlobs, newChat, updateActiveThreadId])

  const delThread = useCallback(async (tid) => {
    await ky(`/api/threads/${tid}`, { method: 'DELETE' })
    if (!authName) await deleteLocalThread(getGuestDeviceId(), tid)
    if (activeThreadIdRef.current === tid) newChat()
    loadThreads(kw.trim())
  }, [authName, kw, loadThreads, newChat])

  const clearGuestLocal = useCallback(async () => {
    await clearGuestDeviceData(getGuestDeviceId(), { rotateDevice: true, clearCookie: true })
    newChat()
    setThreads([])
  }, [newChat])

  useEffect(() => {
    if (authName || loading || !messages.length) return
    const tid = activeThreadId
    const did = getGuestDeviceId()
    if (!tid || !did) return
    const metaT = threads.find((t) => t.thread_id === tid)
    const firstUser = messages.find((m) => m.role === 'user')?.text || '新会话'
    saveLocalThread(did, {
      thread_id: tid,
      title: metaT?.title || firstUser.slice(0, 40),
      school: metaT?.school ?? null,
      messages,
      updated_at: new Date().toISOString(),
      synced: true,
    })
  }, [activeThreadId, loading, messages, threads, authName])

  useEffect(() => {
    const onLeave = () => {
      const tid = activeThreadIdRef.current
      const ms = messagesRef.current
      if (!tid || !ms.length) return
      const firstUser = ms.find((m) => m.role === 'user')?.text || '新会话'
      if (!authName) {
        const did = getGuestDeviceId()
        if (did) {
          saveLocalThread(did, {
            thread_id: tid,
            title: firstUser.slice(0, 40),
            messages: ms,
            updated_at: new Date().toISOString(),
            synced: !loadingRef.current,
          })
        }
      }
      if (loadingRef.current && activeRidRef.current) detachAsk(activeRidRef.current)
    }
    window.addEventListener('pagehide', onLeave)
    return () => window.removeEventListener('pagehide', onLeave)
  }, [authName])

  const attach = useCallback(async (file) => {
    if (!file || !String(file.type || '').startsWith('image/')) return
    try {
      const c = await compressImage(file)
      setImg((prev) => { if (prev) URL.revokeObjectURL(prev.url); return c })
    } catch (e) { message.error(e.message || '图片处理失败') }
  }, [])
  const onPaste = useCallback((e) => {
    const item = [...(e.clipboardData?.items || [])].find((i) => i.type?.startsWith('image/'))
    if (item) { e.preventDefault(); attach(item.getAsFile()) }
  }, [attach])
  const onDrop = useCallback((e) => {
    const f = e.dataTransfer?.files?.[0]
    if (f && String(f.type || '').startsWith('image/')) { e.preventDefault(); attach(f) }
  }, [attach])
  const dropImg = useCallback(() => {
    setImg((prev) => { if (prev) URL.revokeObjectURL(prev.url); return null })
  }, [])

  const doLogout = useCallback(() => {
    ['ky_name', 'ky_token', 'ky_tier', 'ky_platform_jwt'].forEach((k) => safeStorageRemove(k))
    const own = safeStorageGet('ky_owner', '')
    if (!own.startsWith('d:')) safeStorageRemove('ky_owner')
    try { sessionStorage.removeItem('ky_gate') } catch { /* ignore */ }
    try { fetch('/api/v2/auth/logout', { method: 'POST', credentials: 'include', keepalive: true }).catch(() => {}) } catch { /* ignore */ }
    location.reload()
  }, [])

  const loadMemory = useCallback(async () => {
    try {
      const r = await ky('/api/memory')
      const j = await r.json()
      setMem(j.items || [])
    } catch { setMem([]) }
  }, [])
  useEffect(() => { if (panelOpen) loadMemory() }, [panelOpen, loadMemory])
  useEffect(() => { if (panelOpen) setMDetail(false) }, [panelOpen])

  const addMemory = useCallback(async () => {
    const t = memText.trim()
    if (!t || memBusy) return
    setMemBusy(true)
    try {
      const r = await ky('/api/memory', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({ text: t }).toString(),
      })
      const j = await r.json().catch(() => ({}))
      if (!r.ok) { message.error(j.detail || '添加失败'); return }
      setMemText('')
      loadMemory()
    } finally { setMemBusy(false) }
  }, [loadMemory, memBusy, memText])

  const delMemory = useCallback(async (id) => {
    try { await ky(`/api/memory/${id}`, { method: 'DELETE' }); loadMemory() } catch { /* ignore */ }
  }, [loadMemory])

  const clearMemory = useCallback(() => {
    Modal.confirm({
      title: '清空个人记忆',
      content: '清空你的全部笔记和会话摘要？只影响你自己，且不可撤销。',
      okText: '确认清空',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        try { await ky('/api/memory', { method: 'DELETE' }); loadMemory() } catch { /* ignore */ }
      },
    })
  }, [loadMemory])

  const resetUiPrefs = useCallback(() => {
    updateEffort('low')
    setDensity('default')
    setAutoCite(false)
    safeStorageSet('ky_auto_cite', '0')
    safeStorageRemove('ky_web')
    safeStorageRemove('ky_lane')
  }, [updateEffort])

  const curThread = threads.find((t) => t.thread_id === activeThreadId)
  useEffect(() => {
    onTitle?.(curThread ? (curThread.title || '') : '')
  }, [curThread, onTitle])

  const openRenameDialog = useCallback((t) => {
    if (!t?.thread_id) return
    setRenameDlg({ open: true, tid: t.thread_id, value: t.title || '' })
  }, [])

  const submitRenameDialog = useCallback(async () => {
    const name = (renameDlg.value || '').trim()
    const tidTarget = renameDlg.tid
    setRenameDlg({ open: false, tid: '', value: '' })
    if (!name || !tidTarget) return
    await ky(`/api/threads/${tidTarget}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams({ title: name }).toString(),
    })
    loadThreads(kw.trim())
  }, [kw, loadThreads, renameDlg])

  const renameTitle = useCallback(() => {
    if (curThread) openRenameDialog(curThread)
  }, [curThread, openRenameDialog])

  useEffect(() => {
    const onKey = (e) => {
      if (!(e.metaKey || e.ctrlKey)) return
      const k = (e.key || '').toLowerCase()
      if (k === 'k') {
        e.preventDefault()
        if (isMobile) setMobOpen(true)
        else if (sideCollapsed && setSideCollapsed) setSideCollapsed(false)
        setSearchOpen(true)
        setTimeout(() => searchRef.current?.focus?.(), 80)
      } else if (k === 'o' && e.shiftKey) {
        e.preventDefault()
        newChat()
        setMobOpen(false)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [isMobile, newChat, sideCollapsed, setMobOpen, setSideCollapsed])

  const _doAsk = useCallback(async (q, image) => {
    if (loadingRef.current) return
    loadingRef.current = true
    const gen = ++askGenRef.current
    const ac = new AbortController()
    abortRef.current = ac
    userStoppedRef.current = false
    activeRidRef.current = ''
    isAtBottomRef.current = true
    const fresh = () => askGenRef.current === gen
    setLoading(true)
    const aid = `a${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`
    const uidx = `u${aid}`
    activeAidRef.current = aid
    useChatStreamStore.getState().startStream(aid, '')
    setMessages((ms) => [
      ...ms,
      { role: 'user', text: q, steps: [], thinking: '', charts: [], citations: [], webimgs: [], images: image ? [image.url] : [], _id: uidx },
      { role: 'assistant', text: '', steps: [], thinking: '', charts: [], citations: [], webimgs: [], q, _id: aid, live: true, stopped: false, canContinue: false, requestId: '', _t0: performance.now() },
    ])
    if (activeThreadIdRef.current) upsertLiveThread(activeThreadIdRef.current, q, true)
    const patch = (fn) => { if (fresh()) setMessages((ms) => ms.map((x) => (x._id === aid ? { ...x, ...fn(x) } : x))) }
    let tokBuf = ''
    let thinkBuf = ''
    let rafHandle = 0
    const flushStreamBuf = () => {
      if (rafHandle) { window.cancelAnimationFrame(rafHandle); rafHandle = 0 }
      if (!tokBuf && !thinkBuf) return
      const dt = tokBuf
      const dk = thinkBuf
      tokBuf = ''
      thinkBuf = ''
      if (fresh()) useChatStreamStore.getState().appendChunk(dt, dk)
    }
    const scheduleFlush = () => { if (!rafHandle) rafHandle = window.requestAnimationFrame(flushStreamBuf) }
    try {
      await askStream(q, {
        onMeta: (m) => {
          if (!fresh()) return
          if (m.thread_id) {
            updateActiveThreadId(m.thread_id)
            upsertLiveThread(m.thread_id, q, true)
            if (m.request_id) liveStreamsRef.current.set(m.thread_id, { requestId: m.request_id, q, startedAt: Date.now() })
          }
          if (m.request_id) {
            activeRidRef.current = m.request_id
            patch(() => ({ requestId: m.request_id }))
            if (activeThreadIdRef.current) liveStreamsRef.current.set(activeThreadIdRef.current, { requestId: m.request_id, q, startedAt: Date.now() })
          }
        },
        onStep: (s) => { flushStreamBuf(); patch((m) => ({ steps: [...m.steps, s] })) },
        onThinking: (t) => { thinkBuf += (t.text || ''); scheduleFlush() },
        onToken: (t) => { tokBuf += (t.text || ''); scheduleFlush() },
        onNotice: (n) => patch(() => ({ notice: n.text })),
        onQueue: (p) => patch(() => ({ notice: `排队中${p?.position ? `（第 ${p.position} 位）` : ''}，请稍候…` })),
        onChart: (c) => patch((m) => ({ charts: [...m.charts, c] })),
        onWebImg: (im) => patch((m) => ({ webimgs: [...m.webimgs, im] })),
        onCitations: (c) => patch(() => ({ citations: c })),
        onDone: (d) => {
          flushStreamBuf()
          if (!fresh()) return
          const snap = useChatStreamStore.getState()
          const isStopped = !!d.stopped
          patch((m) => ({
            verify: d.verify,
            text: d.final_text ?? (snap.text || m.text),
            thinking: snap.thinking || m.thinking,
            live: false,
            stopped: isStopped,
            numericCorrected: !!d.numeric_corrected,
            numericUnmatched: d.numeric_unmatched || m.numericUnmatched || [],
            completion: d.completion || m.completion,
            canContinue: !!(d.can_continue ?? isStopped),
            requestId: d.request_id || m.requestId,
            facetedCtx: d.faceted_ctx || m.facetedCtx,
            briefCard: d.brief_card || m.briefCard,
            conflict: d.conflict || m.conflict,
            suggestions: d.suggestions || [],
            notice: isStopped
              ? (snap.text || d.final_text ? '已暂停生成，可点击「继续生成」接续输出' : '已停止生成')
              : (m.notice?.startsWith('排队中') ? '' : m.notice),
            elapsedMs: d.elapsed_s ? Math.round(d.elapsed_s * 1000) : Math.round(performance.now() - (m._t0 || performance.now())),
          }))
          useChatStreamStore.getState().stopStream()
          if (d.inherited) patch(() => ({ inherited: d.inherited }))
          if (d.image_ids?.length) {
            setMessages((ms) => ms.map((x) => (x._id === uidx ? { ...x, imageIds: d.image_ids } : x)))
          }
          loadThreads(kw.trim())
        },
      }, { effort, web: 'auto', image, signal: ac.signal })
    } catch (e) {
      flushStreamBuf()
      const snapText = useChatStreamStore.getState().text
      if (e?.name === 'AbortError') {
        if (userStoppedRef.current && fresh()) {
          patch((m) => ({
            text: snapText || m.text,
            live: false,
            stopped: true,
            canContinue: true,
            notice: snapText ? '已暂停生成，可点击「继续生成」接续输出' : '已停止生成',
            elapsedMs: Math.round(performance.now() - (m._t0 || performance.now())),
          }))
          loadThreads(kw.trim())
        }
      } else {
        patch((m) => ({ text: snapText || m.text, notice: e.message, live: false }))
        const expired = e?.code === 'guest_session_required'
        const needReverify = e?.reverifyRequired === true || expired
        if (needReverify || (e?.status === 429 && e?.upgradeRequired)) {
          setQuota({ open: true, message: e.message, reverify: needReverify, expired })
        }
      }
    } finally {
      flushStreamBuf()
      if (abortRef.current === ac) abortRef.current = null
      if (fresh()) {
        useChatStreamStore.getState().stopStream()
        activeAidRef.current = ''
        setLoading(false)
        loadingRef.current = false
        const ftid = activeThreadIdRef.current
        if (ftid) {
          liveStreamsRef.current.delete(ftid)
          setThreads((prev) => prev.map((t) => (t.thread_id === ftid ? { ...t, streaming: false, active_request_id: '' } : t)))
        }
      }
    }
  }, [effort, kw, loadThreads, updateActiveThreadId, upsertLiveThread])

  const stopAsk = useCallback(async () => {
    if (!loadingRef.current || userStoppedRef.current) return
    askGenRef.current += 1
    const gen = askGenRef.current
    const ac = abortRef.current
    const rid = activeRidRef.current
    const aid = activeAidRef.current
    const tid = activeThreadIdRef.current
    const snapText = useChatStreamStore.getState().text
    userStoppedRef.current = true
    if (tid) liveStreamsRef.current.delete(tid)
    abortRef.current?.abort()
    abortRef.current = null
    useChatStreamStore.getState().stopStream()
    setLoading(false)
    loadingRef.current = false
    if (aid) {
      setMessages((ms) => ms.map((x) => (x._id === aid ? {
        ...x,
        text: snapText || x.text,
        live: false,
        stopped: true,
        canContinue: false,
        notice: '正在停止并保存进度…',
        elapsedMs: Math.round(performance.now() - (x._t0 || performance.now())),
      } : x)))
    }
    const stopState = rid ? await cancelAsk(rid) : null
    // Guard fixed: `||` instead of `&&` so either generation or thread change aborts stale update.
    if (askGenRef.current !== gen || activeThreadIdRef.current !== tid) return
    if (ac && abortRef.current && abortRef.current !== ac) return
    const canContinue = Boolean(stopState && (stopState.paused || stopState.already_done))
    if (aid) {
      setMessages((ms) => ms.map((x) => (x._id === aid ? {
        ...x,
        live: false,
        stopped: true,
        canContinue,
        notice: canContinue
          ? (x.text ? '已暂停生成，可点击「继续生成」接续输出' : '已停止生成')
          : '已请求停止，稍后可切换会话或重试',
      } : x)))
    }
    loadThreads(kw.trim())
  }, [kw, loadThreads])

  // `_doContinue` now uses the same 16ms rAF batching + Zustand transient store as `_doAsk`!
  const _doContinue = useCallback(async (targetMsg) => {
    if (!targetMsg || loadingRef.current) return
    loadingRef.current = true
    const gen = ++askGenRef.current
    const ac = new AbortController()
    abortRef.current = ac
    userStoppedRef.current = false
    activeRidRef.current = ''
    const aid = targetMsg._id
    activeAidRef.current = aid
    const fresh = () => askGenRef.current === gen
    setLoading(true)
    useChatStreamStore.getState().startStream(aid, targetMsg.text || '')
    const patch = (fn) => { if (fresh()) setMessages((ms) => ms.map((x) => (x._id === aid ? { ...x, ...fn(x) } : x))) }
    patch(() => ({ live: true, stopped: false, canContinue: false, notice: '', _t0: performance.now() }))
    const curTid = activeThreadIdRef.current
    if (curTid) upsertLiveThread(curTid, targetMsg.q, true)
    let tokBuf = ''
    let rafHandle = 0
    const flushContinueBuf = () => {
      if (rafHandle) { window.cancelAnimationFrame(rafHandle); rafHandle = 0 }
      if (!tokBuf) return
      const dt = tokBuf
      tokBuf = ''
      if (fresh()) useChatStreamStore.getState().appendChunk(dt, '')
    }
    const scheduleContinue = () => { if (!rafHandle) rafHandle = window.requestAnimationFrame(flushContinueBuf) }
    try {
      await continueStream({
        requestId: targetMsg.requestId || '',
        threadId: activeThreadIdRef.current || '',
        partialText: targetMsg.text || '',
        q: targetMsg.q || '',
      }, {
        onMeta: (m) => {
          if (!fresh()) return
          if (m.thread_id) {
            updateActiveThreadId(m.thread_id)
            upsertLiveThread(m.thread_id, targetMsg.q, true)
          }
          if (m.request_id) {
            activeRidRef.current = m.request_id
            patch(() => ({ requestId: m.request_id }))
          }
        },
        onStep: (s) => { flushContinueBuf(); patch((m) => ({ steps: [...(m.steps || []), s] })) },
        onToken: (t) => { tokBuf += (t.text || ''); scheduleContinue() },
        onNotice: (n) => patch(() => ({ notice: n.text })),
        onChart: (c) => patch((m) => {
          if (!c) return { charts: m.charts || [] }
          const prev = m.charts || []
          const idx = prev.findIndex((x) => x?.type === c.type && (x?.title || '') === (c.title || ''))
          if (idx >= 0) {
            const next = [...prev]
            next[idx] = c
            return { charts: next }
          }
          return { charts: [...prev, c] }
        }),
        onWebImg: (im) => patch((m) => ({ webimgs: [...(m.webimgs || []), im] })),
        onCitations: (c) => patch(() => ({ citations: c || [] })),
        onDone: (d) => {
          flushContinueBuf()
          if (!fresh()) return
          const snapText = useChatStreamStore.getState().text
          const isStopped = !!d.stopped
          patch((m) => ({
            verify: d.verify,
            text: d.final_text ?? (snapText || m.text),
            live: false,
            numericCorrected: !!d.numeric_corrected,
            numericUnmatched: d.numeric_unmatched || m.numericUnmatched || [],
            completion: d.completion || m.completion,
            stopped: isStopped,
            canContinue: !!(d.can_continue ?? isStopped),
            requestId: d.request_id || m.requestId,
            facetedCtx: d.faceted_ctx || m.facetedCtx,
            briefCard: d.brief_card || m.briefCard,
            conflict: d.conflict || m.conflict,
            suggestions: d.suggestions || [],
            notice: isStopped ? '已暂停生成，可继续续写' : '',
            elapsedMs: (m.elapsedMs || 0) + (d.elapsed_s ? Math.round(d.elapsed_s * 1000) : Math.round(performance.now() - (m._t0 || performance.now()))),
          }))
          useChatStreamStore.getState().stopStream()
          loadThreads(kw.trim())
        },
      }, { signal: ac.signal })
    } catch (e) {
      flushContinueBuf()
      const snapText = useChatStreamStore.getState().text
      if (e?.name === 'AbortError') {
        if (userStoppedRef.current && fresh()) {
          patch((m) => ({
            text: snapText || m.text,
            live: false,
            stopped: true,
            canContinue: true,
            notice: snapText ? '已暂停生成，可点击「继续生成」接续输出' : '已停止生成',
          }))
          loadThreads(kw.trim())
        }
      } else {
        patch((m) => ({ text: snapText || m.text, notice: e.message, live: false, stopped: true, canContinue: true }))
        const expired = e?.code === 'guest_session_required'
        const needReverify = e?.reverifyRequired === true || expired
        if (needReverify || (e?.status === 429 && e?.upgradeRequired)) {
          setQuota({ open: true, message: e.message, reverify: needReverify, expired })
        }
      }
    } finally {
      flushContinueBuf()
      if (abortRef.current === ac) abortRef.current = null
      if (fresh()) {
        useChatStreamStore.getState().stopStream()
        activeAidRef.current = ''
        setLoading(false)
        loadingRef.current = false
        const ftid = activeThreadIdRef.current
        if (ftid) {
          liveStreamsRef.current.delete(ftid)
          setThreads((prev) => prev.map((t) => (t.thread_id === ftid ? { ...t, streaming: false, active_request_id: '' } : t)))
        }
      }
    }
  }, [kw, loadThreads, updateActiveThreadId, upsertLiveThread])

  const ask = useCallback(() => {
    const q = input.trim()
    if ((!q && !img) || loadingRef.current) return
    const im = img
    setInput('')
    setImg(null)
    _doAsk(q, im)
  }, [_doAsk, img, input])

  // Expose imperative API via effect (zero render-time ref mutation).
  useEffect(() => {
    askRef.current = (preset) => {
      if (preset !== undefined) setInput('')
      _doAsk(preset)
    }
    if (apiRef) {
      apiRef.current = {
        newChat,
        openSettings: () => setPanelOpen(true),
        renameTitle,
        ask: (q) => askRef.current?.(q),
      }
    }
  }, [_doAsk, apiRef, newChat, renameTitle])

  const onRadarAsk = useCallback((prompt) => {
    if (askRef.current) askRef.current(prompt)
    else setInput(prompt)
  }, [])

  const onPickSub = useCallback((q) => {
    if (askRef.current) askRef.current(q)
  }, [])

  const composerNode = (
    <ChatComposer
      input={input}
      setInput={setInput}
      img={img}
      dropImg={dropImg}
      fileRef={fileRef}
      attach={attach}
      onPaste={onPaste}
      onDrop={onDrop}
      effort={effort}
      updateEffort={updateEffort}
      loading={loading}
      isMobile={isMobile}
      ask={ask}
      stopAsk={stopAsk}
    />
  )

  return (
    <div className="ky-chat-layout">
      <ChatSidebar
        mobOpen={mobOpen}
        setMobOpen={setMobOpen}
        sideCollapsed={sideCollapsed}
        setSideCollapsed={setSideCollapsed}
        isMobile={isMobile}
        searchOpen={searchOpen}
        setSearchOpen={setSearchOpen}
        searchRef={searchRef}
        kw={kw}
        setKw={setKw}
        newChat={newChat}
        onOpenQuery={onOpenQuery}
        openBustRadar={openBustRadar}
        setCalendarOpen={setCalendarOpen}
        setFeedbackOpen={setFeedbackOpen}
        setSurveyOpen={setSurveyOpen}
        surveyClaimed={surveyClaimed}
        onPickSub={onPickSub}
        authName={authName}
        onOpenAuth={onOpenAuth}
        threads={threads}
        activeThreadId={activeThreadId}
        loading={loading}
        openThread={openThread}
        renameThread={openRenameDialog}
        delThread={delThread}
        accountMenuOpen={accountMenuOpen}
        setAccountMenuOpen={setAccountMenuOpen}
        setSec={setSec}
        setPanelOpen={setPanelOpen}
        tier={tier}
        doLogout={doLogout}
      />

      {mobOpen && (
        <div className="ky-scrim" role="button" tabIndex={-1} aria-label="关闭会话列表" onClick={() => setMobOpen(false)} />
      )}

      <div className="ky-main">
        <div className={`ky-messages ${!messages.length && !loading ? 'is-empty' : ''}`} ref={listRef} onClick={handleCiteClick}>
          {!messages.length && !loading && (
            <EmptyState
              onPick={onPickSub}
              onOpenRadar={openBustRadar}
              composer={composerNode}
            />
          )}
          <MessageList
            messages={messages}
            dark={dark}
            autoCite={autoCite}
            loading={loading}
            editIdx={editIdx}
            editVal={editVal}
            setEditIdx={setEditIdx}
            setEditVal={setEditVal}
            activeThreadId={activeThreadId}
            setMessages={setMessages}
            doAsk={_doAsk}
            doContinue={_doContinue}
            handleFillInput={handleFillInput}
            handleFollowupAsk={handleFollowupAsk}
            handleRegen={handleRegen}
            askRef={askRef}
            setInput={setInput}
          />
          <div ref={endRef} />
        </div>
        {(messages.length > 0 || loading) && composerNode}
      </div>

      <ModalHost
        panelOpen={panelOpen}
        setPanelOpen={setPanelOpen}
        isMobile={isMobile}
        sec={sec}
        setSec={setSec}
        mDetail={mDetail}
        setMDetail={setMDetail}
        dark={dark}
        setDark={setDark}
        density={density}
        setDensity={setDensity}
        autoCite={autoCite}
        setAutoCite={setAutoCite}
        effort={effort}
        updateEffort={updateEffort}
        mem={mem}
        memText={memText}
        setMemText={setMemText}
        memBusy={memBusy}
        addMemory={addMemory}
        delMemory={delMemory}
        clearMemory={clearMemory}
        authName={authName}
        tier={tier}
        limitsInfo={limitsInfo}
        pwdOpen={pwdOpen}
        setPwdOpen={setPwdOpen}
        emailOpen={emailOpen}
        setEmailOpen={setEmailOpen}
        doLogout={doLogout}
        onOpenAuth={onOpenAuth}
        resetUiPrefs={resetUiPrefs}
        feedbackUrl={FEEDBACK_URL}
        clearGuestLocal={clearGuestLocal}
        feedbackOpen={feedbackOpen}
        setFeedbackOpen={setFeedbackOpen}
        surveyOpen={surveyOpen}
        setSurveyOpen={setSurveyOpen}
        setSurveyClaimed={setSurveyClaimed}
        calendarOpen={calendarOpen}
        setCalendarOpen={setCalendarOpen}
        radarState={radarState}
        setRadarState={setRadarState}
        onRadarAsk={onRadarAsk}
        renewOpen={renewOpen}
        guestDeviceId={getGuestDeviceId()}
        renewExpired={renewExpired}
        resolveInlineRenew={resolveInlineRenew}
        renameDlg={renameDlg}
        setRenameDlg={setRenameDlg}
        submitRenameDialog={submitRenameDialog}
        quota={quota}
        setQuota={setQuota}
        requestInlineRenew={requestInlineRenew}
      />
    </div>
  )
}

export { MarkdownBlock, MD_PLUGINS }
export default ChatPage
