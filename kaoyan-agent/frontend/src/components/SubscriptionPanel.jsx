// W5a + W1：我的关注 Watchlist（订阅管理 + 今日发现 + 页加载/焦点未读更新，无长连接 SSE）
import React, { useCallback, useEffect, useState } from 'react'
import { Badge, Button, Drawer, Empty, Input, Space, Tabs, Tag, message } from 'antd'
import { Bell, Plus, Trash2 } from 'lucide-react'
import { ky } from '../lib/client'

const LAST_READ_KEY = 'ky_feed_last_read_ts'

const KIND_META = {
  subject_change: { label: '科目改考', color: 'orange' },
  plan_shock: { label: '名额异动', color: 'purple' },
  release_update: { label: '官网更新', color: 'blue' },
  data_fix: { label: '纠错核实', color: 'green' },
  calendar_milestone: { label: '考期节点', color: 'cyan' },
  calendar: { label: '考期节点', color: 'cyan' },
  sla_alert: { label: '异常告警', color: 'red' },
}

export default function SubscriptionPanel({ onPick }) {
  const [open, setOpen] = useState(false)
  const [subs, setSubs] = useState([])
  const [feed, setFeed] = useState([])
  const [todayFeed, setTodayFeed] = useState([])
  const [unread, setUnread] = useState(0)
  const [expandedGroups, setExpandedGroups] = useState({})
  const [school, setSchool] = useState('')
  const [majorCode, setMajorCode] = useState('')
  const [topic, setTopic] = useState('')
  const [busy, setBusy] = useState(false)

  const getLastRead = () => {
    try { return localStorage.getItem(LAST_READ_KEY) || '' } catch { return '' }
  }

  const [unauthStop, setUnauthStop] = useState(false)
  const refreshUnread = useCallback(async () => {
    if (unauthStop) return
    try {
      const since = getLastRead()
      const q = since ? `?since=${encodeURIComponent(since)}` : ''
      const r = await ky(`/api/feed/unread${q}`)
      if (r.status === 401 || r.status === 403) {
        setUnauthStop(true)
        setUnread(0)
        return
      }
      if (r.ok) {
        const d = await r.json()
        setUnread(Number(d.unread_count || 0))
      }
    } catch { /* ignore */ }
  }, [unauthStop])

  const loadAll = useCallback(async () => {
    setBusy(true)
    setUnauthStop(false)
    try {
      const [sRes, fRes, tRes] = await Promise.all([
        ky('/api/subscriptions').then(r => {
          if (r.status === 401 || r.status === 403) { setUnauthStop(true); return { items: [] } }
          return r.ok ? r.json() : { items: [] }
        }),
        ky('/api/feed?limit=30').then(r => (r.ok ? r.json() : { items: [] })),
        ky('/api/feed?today=1&limit=15').then(r => (r.ok ? r.json() : { items: [] })),
      ])
      setSubs(sRes.items || [])
      setFeed(fRes.items || [])
      setTodayFeed(tRes.items || [])
    } catch { /* ignore */ } finally {
      setBusy(false)
    }
  }, [])

  useEffect(() => {
    refreshUnread()
    const onFocus = () => { refreshUnread() }
    window.addEventListener('focus', onFocus)
    return () => window.removeEventListener('focus', onFocus)
  }, [refreshUnread])

  useEffect(() => {
    if (open) loadAll()
  }, [open, loadAll])

  const markRead = () => {
    try {
      const newest = feed[0]?.created_at || new Date().toISOString().slice(0, 19) + '+00:00'
      localStorage.setItem(LAST_READ_KEY, newest)
    } catch { /* ignore */ }
    setUnread(0)
  }

  const addSub = async (presetTopic = null) => {
    const sch = school.trim()
    const mc = majorCode.trim()
    const tp = (presetTopic != null ? presetTopic : topic).trim()
    if (!sch && !mc && !tp) {
      message.warning('请至少填写院校、专业码或关注话题之一')
      return
    }
    try {
      const _now = new Date()
      const _defYear = (_now.getMonth() + 1 === 12 && _now.getDate() >= 26) ? _now.getFullYear() + 2 : _now.getFullYear() + 1
      const r = await ky('/api/subscriptions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          kind: mc ? 'school_major' : (sch ? 'school' : 'topic'),
          school: sch,
          major_code: mc,
          year: _defYear,
          topic: tp,
        }),
      })
      if (r.ok) {
        message.success('已加入关注与动态监控')
        setSchool('')
        setMajorCode('')
        setTopic('')
        await loadAll()
        await refreshUnread()
      } else {
        message.error('添加订阅失败')
      }
    } catch {
      message.error('网络异常')
    }
  }

  const removeSub = async (id) => {
    try {
      const r = await ky(`/api/subscriptions/${id}`, { method: 'DELETE' })
      if (r.ok) {
        setSubs(prev => prev.filter(x => x.id !== id))
      } else {
        message.error(`移除订阅失败（${r.status}）`)
      }
    } catch {
      message.error('网络异常，未能移除订阅')
    }
  }

  const groupFeedItems = (items) => {
    const groups = []
    const byKey = new Map()
    const seenSig = new Set()
    for (const it of items || []) {
      const sig = `${it.kind || ''}|${it.school || ''}|${it.major_code || ''}|${it.title || ''}`
      if (seenSig.has(sig)) continue
      seenSig.add(sig)
      const day = String(it.created_at || '').slice(0, 10)
      const sch = String(it.school || '').trim()
      const gKey = sch ? `${sch}|${it.kind || ''}|${day}` : `single:${it.id}`
      if (byKey.has(gKey)) {
        byKey.get(gKey).children.push(it)
      } else {
        const g = { key: gKey, head: it, children: [it] }
        byKey.set(gKey, g)
        groups.push(g)
      }
    }
    return groups
  }

  const renderFeedList = (items, emptyHint) => {
    if (!items?.length) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={emptyHint} />
    const groups = groupFeedItems(items)
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        {groups.map((grp) => {
          const it = grp.head
          const km = KIND_META[it.kind] || { label: it.topic || '动态', color: 'default' }
          const multi = grp.children.length > 1
          const isExp = !!expandedGroups[grp.key]
          const majorTags = grp.children.map((x) => x.major_code).filter(Boolean)
          return (
            <div
              key={grp.key}
              style={{
                border: '1px solid var(--ky-border)',
                borderRadius: 8,
                padding: '8px 10px',
                fontSize: 12,
              }}
            >
              <div
                onClick={() => {
                  if (multi) {
                    setExpandedGroups((prev) => ({ ...prev, [grp.key]: !prev[grp.key] }))
                  } else if (onPick) {
                    onPick(`${it.school || ''} ${it.major_code || ''} ${it.title || ''}`.trim())
                    setOpen(false)
                  }
                }}
                style={{ cursor: (multi || onPick) ? 'pointer' : 'default' }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 4 }}>
                  <Tag color={km.color}>{km.label}</Tag>
                  {it.school && <b>{it.school}</b>}
                  {!multi && it.major_code && <span>{it.major_code}</span>}
                  {multi && <Tag color="blue">共 {grp.children.length} 个专业</Tag>}
                  <span style={{ marginLeft: 'auto', color: 'var(--ky-text-muted)', fontSize: 11 }}>
                    {String(it.created_at || '').slice(0, 10)}
                  </span>
                </div>
                <div style={{ fontWeight: 500, marginBottom: 2 }}>
                  {multi
                    ? `${it.school} ${it.year || ''} ${km.label}（${majorTags.slice(0, 3).join('、')}${majorTags.length > 3 ? ` 等${majorTags.length}项` : ''}）`
                    : it.title}
                </div>
                <div style={{ color: 'var(--ky-text-muted)' }}>
                  {multi ? (isExp ? '点击下方单条可带入对话追问（点击此处收起）' : '同校同日多个专业同步变更，点击展开查看明细') : it.body}
                </div>
              </div>
              {multi && isExp && (
                <div style={{ marginTop: 8, paddingTop: 6, borderTop: '1px dashed var(--ky-border)', display: 'flex', flexDirection: 'column', gap: 6 }}>
                  {grp.children.map((subIt) => (
                    <div
                      key={subIt.id}
                      onClick={() => {
                        if (onPick) {
                          onPick(`${subIt.school || ''} ${subIt.major_code || ''} ${subIt.title || ''}`.trim())
                          setOpen(false)
                        }
                      }}
                      style={{ padding: '4px 6px', borderRadius: 6, background: 'var(--ky-surface-2, var(--ky-surface-sub))', cursor: onPick ? 'pointer' : 'default' }}
                    >
                      <div><b>{subIt.major_code || ''}</b> · {subIt.title}</div>
                      <div style={{ color: 'var(--ky-text-muted)', fontSize: 11 }}>{subIt.body}</div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )
        })}
      </div>
    )
  }

  return (
    <>
      <Badge count={unread} size="small" overflowCount={99}>
        <Button
          size="small"
          icon={<Bell size={13} />}
          onClick={() => setOpen(true)}
          data-testid="subscription-panel-btn"
        >
          关注动态
        </Button>
      </Badge>
      <Drawer
        title="我的关注与研招雷达 (2027)"
        open={open}
        onClose={() => setOpen(false)}
        width="min(440px, 100vw)"
        extra={
          unread > 0 ? <Button size="small" onClick={markRead}>全部标已读</Button> : null
        }
        data-testid="subscription-drawer"
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10, marginBottom: 14 }}>
          <Space.Compact style={{ width: '100%' }}>
            <Input
              size="small"
              placeholder="院校全称（如：兰州大学）"
              value={school}
              onChange={(e) => setSchool(e.target.value)}
            />
            <Input
              size="small"
              style={{ width: 120 }}
              placeholder="专业码(可选)"
              value={majorCode}
              onChange={(e) => setMajorCode(e.target.value)}
            />
            <Button size="small" type="primary" icon={<Plus size={12} />} onClick={() => addSub()}>
              关注
            </Button>
          </Space.Compact>
          <Space wrap size={4}>
            <span style={{ fontSize: 12, color: '#888' }}>快捷订阅话题：</span>
            {['科目改考', '名额异动', '考期节点', '监控公告'].map((t) => (
              <Tag
                key={t}
                style={{ cursor: 'pointer' }}
                onClick={() => addSub(t)}
              >
                + {t}
              </Tag>
            ))}
          </Space>
          {subs.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
              {subs.map((s) => (
                <Tag
                  key={s.id}
                  closable
                  closeIcon={<Trash2 size={11} />}
                  onClose={(e) => { e.preventDefault(); removeSub(s.id) }}
                  color="blue"
                >
                  {[s.school, s.major_code, s.topic].filter(Boolean).join(' · ') || '全库动态'}
                </Tag>
              ))}
            </div>
          )}
        </div>

        <Tabs
          size="small"
          items={[
            {
              key: 'mine',
              label: `关注动态 (${feed.length})`,
              children: busy
                ? <div style={{ color: '#888', fontSize: 12 }}>加载中…</div>
                : renderFeedList(feed, '添加关注的院校或话题后，这里的动态（改考/缩招/公告更新/纠错修复）会自动汇聚。'),
            },
            {
              key: 'today',
              label: `今日全网异动 (${todayFeed.length})`,
              children: renderFeedList(todayFeed, '今日暂无新增公告异动'),
            },
          ]}
        />
      </Drawer>
    </>
  )
}
