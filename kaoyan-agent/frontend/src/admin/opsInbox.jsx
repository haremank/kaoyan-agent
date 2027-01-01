// Ops Inbox 管理台工作台（接线 /api/admin/ops/* 全 13 个端点；仅挂独立管理台）。
import React, { useCallback, useEffect, useState } from 'react'
import {
  Alert, Button, Card, Descriptions, Drawer, Input, Modal, Select, Space,
  Switch, Table, Tabs, Tag, Typography, message,
} from 'antd'
import { api, errText, fmtTime, formBody, safeHttpUrl } from '../adminUtil'

const { Text } = Typography

const STATE_OPTIONS = [
  'new', 'triaged', 'needs_info', 'investigating',
  'reproduced', 'fix_ready', 'pr_open', 'verified',
  'closed', 'duplicate', 'wontfix', 'blocked',
].map((s) => ({ value: s, label: s }))

const STATE_COLOR = {
  new: 'blue',
  triaged: 'cyan',
  needs_info: 'orange',
  investigating: 'gold',
  reproduced: 'lime',
  fix_ready: 'purple',
  pr_open: 'magenta',
  verified: 'geekblue',
  closed: 'green',
  duplicate: 'default',
  wontfix: 'default',
  blocked: 'red',
}

const ALLOWED_NEXT = {
  new: ['triaged', 'duplicate', 'wontfix', 'blocked'],
  triaged: ['investigating', 'needs_info', 'duplicate', 'wontfix', 'blocked'],
  needs_info: ['triaged', 'investigating', 'wontfix', 'blocked'],
  investigating: ['reproduced', 'needs_info', 'blocked', 'wontfix'],
  reproduced: ['fix_ready', 'blocked', 'wontfix'],
  fix_ready: ['pr_open', 'blocked', 'wontfix'],
  pr_open: ['verified', 'blocked', 'wontfix'],
  verified: ['closed', 'blocked'],
}

export function OpsInboxTab({ refreshKey }) {
  const [subTab, setSubTab] = useState('tickets')
  const [lanesMeta, setLanesMeta] = useState({ lanes: {}, llm_enabled: false, worker_enabled: false })

  // 事件分页与筛选
  const [evRows, setEvRows] = useState([])
  const [evTotal, setEvTotal] = useState(0)
  const [evPage, setEvPage] = useState(1)
  const [evKind, setEvKind] = useState('')
  const [evCategory, setEvCategory] = useState('')
  const [evLoading, setEvLoading] = useState(false)

  // 工单分页与筛选
  const [tkRows, setTkRows] = useState([])
  const [tkTotal, setTkTotal] = useState(0)
  const [tkPage, setTkPage] = useState(1)
  const [tkState, setTkState] = useState('')
  const [tkLane, setTkLane] = useState('')
  const [tkLoading, setTkLoading] = useState(false)

  // 抑制规则与 Watchdog
  const [rules, setRules] = useState([])
  const [rulesLoading, setRulesLoading] = useState(false)
  const [wdResult, setWdResult] = useState(null)
  const [err, setErr] = useState('')

  // 工单详情抽屉
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [detail, setDetail] = useState(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [nextState, setNextState] = useState('triaged')
  const [reason, setReason] = useState('')
  const [cleanClone, setCleanClone] = useState('')
  const [fullGate, setFullGate] = useState(false)
  const [negControl, setNegControl] = useState(false)
  const [handoffJson, setHandoffJson] = useState(null)

  const PAGE = 20

  const loadMeta = useCallback(async () => {
    try {
      const [lm, rl] = await Promise.all([
        api('/api/admin/ops/triage/lanes'),
        api('/api/admin/ops/rules'),
      ])
      setLanesMeta(lm || { lanes: [], llm_enabled: false, worker_enabled: false })
      setRules(rl?.items || [])
    } catch (e) {
      setErr(errText(e))
    }
  }, [])

  const loadEvents = useCallback(async (p = 1) => {
    setEvLoading(true)
    try {
      const qs = new URLSearchParams({
        limit: String(PAGE),
        offset: String((p - 1) * PAGE),
      })
      if (evKind) qs.set('kind', evKind.trim())
      if (evCategory) qs.set('category', evCategory.trim())
      const d = await api(`/api/admin/ops/events?${qs.toString()}`)
      setEvRows(d.items || [])
      setEvTotal(d.total || 0)
      setEvPage(p)
      setErr('')
    } catch (e) {
      setErr(errText(e))
      setEvRows([])
    } finally {
      setEvLoading(false)
    }
  }, [evKind, evCategory])

  const loadTickets = useCallback(async (p = 1) => {
    setTkLoading(true)
    try {
      const qs = new URLSearchParams({
        limit: String(PAGE),
        offset: String((p - 1) * PAGE),
      })
      if (tkState) qs.set('state', tkState)
      if (tkLane) qs.set('lane', tkLane)
      const d = await api(`/api/admin/ops/tickets?${qs.toString()}`)
      setTkRows(d.items || [])
      setTkTotal(d.total || 0)
      setTkPage(p)
      setErr('')
    } catch (e) {
      setErr(errText(e))
      setTkRows([])
    } finally {
      setTkLoading(false)
    }
  }, [tkState, tkLane])

  const loadRules = useCallback(async () => {
    setRulesLoading(true)
    try {
      const d = await api('/api/admin/ops/rules')
      setRules(d.items || [])
    } catch (e) {
      setErr(errText(e))
    } finally {
      setRulesLoading(false)
    }
  }, [])

  const refreshAll = useCallback(() => {
    loadMeta()
    loadTickets(tkPage)
    loadEvents(evPage)
  }, [loadMeta, loadTickets, loadEvents, tkPage, evPage])

  useEffect(() => {
    loadMeta()
    loadTickets(1)
    loadEvents(1)
  }, [refreshKey]) // eslint-disable-line react-hooks/exhaustive-deps

  const openTicket = async (ticketId) => {
    setDrawerOpen(true)
    setDetailLoading(true)
    setHandoffJson(null)
    try {
      const d = await api(`/api/admin/ops/tickets/${encodeURIComponent(ticketId)}`)
      setDetail(d)
      const nextList = ALLOWED_NEXT[d?.ticket?.state] || []
      setNextState(nextList[0] || '')
      setReason('')
    } catch (e) {
      message.error(errText(e))
      setDrawerOpen(false)
    } finally {
      setDetailLoading(false)
    }
  }

  const runWatchdog = async () => {
    setBusy(true)
    try {
      const res = await api('/api/admin/ops/watchdog/check', { method: 'POST' })
      setWdResult(res)
      message.success('Watchdog 巡检完成')
      loadTickets(tkPage)
    } catch (e) {
      message.error(errText(e))
    } finally {
      setBusy(false)
    }
  }

  const postAction = async (path, label, opts = {}) => {
    setBusy(true)
    try {
      const res = await api(path, { method: 'POST', ...opts })
      message.success(`${label}成功`)
      if (detail?.ticket?.id) await openTicket(detail.ticket.id)
      loadTickets(tkPage)
      return res
    } catch (e) {
      message.error(errText(e))
      return null
    } finally {
      setBusy(false)
    }
  }

  const handleTransition = () => {
    if (!detail?.ticket?.id) return
    return postAction(
      `/api/admin/ops/tickets/${encodeURIComponent(detail.ticket.id)}/transition`,
      '状态流转',
      {
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({ state: nextState, reason }),
      },
    )
  }

  const handleRunFix = () => {
    if (!detail?.ticket?.id) return
    if (!cleanClone.trim()) {
      message.warning('请填写 clean_clone 允许根目录下的路径')
      return
    }
    Modal.confirm({
      title: '确认启动沙箱修复执行？',
      content: `工单 ${detail.ticket.id} 将在无网只读挂载沙箱内对 clean_clone 执行红→patch→绿验证（不可跳过护栏）。`,
      okText: '确认执行',
      cancelText: '取消',
      onOk: () => postAction(
        `/api/admin/ops/tickets/${encodeURIComponent(detail.ticket.id)}/run-fix`,
        '沙箱修复运行',
        {
          headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
          body: formBody({
            clean_clone: cleanClone.trim(),
            full_gate: String(fullGate),
            negative_control: String(negControl),
          }),
        },
      ),
    })
  }

  const handleHandoff = async () => {
    if (!detail?.ticket?.id) return
    setBusy(true)
    try {
      const res = await api(
        `/api/admin/ops/tickets/${encodeURIComponent(detail.ticket.id)}/handoff`,
        { method: 'POST' },
      )
      setHandoffJson(res)
      message.success('handoff@1 交接包已生成')
      await openTicket(detail.ticket.id)
    } catch (e) {
      message.error(errText(e))
    } finally {
      setBusy(false)
    }
  }

  const handlePromoteRule = async () => {
    if (!detail?.ticket?.id) return
    await postAction(
      `/api/admin/ops/tickets/${encodeURIComponent(detail.ticket.id)}/promote-rule`,
      '沉淀抑制规则',
    )
    loadRules()
  }

  const laneKeys = Array.isArray(lanesMeta.lanes)
    ? lanesMeta.lanes
    : Object.keys(lanesMeta.lanes || {})
  const laneOptions = [
    { value: '', label: '全部通道' },
    ...laneKeys.map((l) => ({ value: l, label: l })),
  ]

  const evCols = [
    { title: '时间', dataIndex: 'ts', key: 'ts', width: 150, render: fmtTime },
    { title: '来源', dataIndex: 'source', key: 'source', width: 90 },
    { title: '类型', dataIndex: 'kind', key: 'kind', width: 110 },
    { title: '分类', dataIndex: 'category', key: 'category', width: 110 },
    { title: '路由', dataIndex: 'route', key: 'route', ellipsis: true },
    {
      title: '状态', dataIndex: 'status_code', key: 'status_code', width: 75,
      render: (v) => <Tag color={v >= 500 ? 'red' : 'default'}>{v ?? '-'}</Tag>,
    },
    {
      title: 'request_id', dataIndex: 'request_id', key: 'request_id', width: 140,
      render: (v) => <Text code copyable={!!v}>{v || '-'}</Text>,
    },
    { title: '次数', dataIndex: 'hits', key: 'hits', width: 65 },
  ]

  const tkCols = [
    {
      title: '工单 ID', dataIndex: 'id', key: 'id', width: 160,
      render: (id) => <a onClick={() => openTicket(id)}>{id}</a>,
    },
    {
      title: '状态', dataIndex: 'state', key: 'state', width: 105,
      render: (s) => <Tag color={STATE_COLOR[s] || 'default'}>{s}</Tag>,
    },
    { title: '通道', dataIndex: 'lane', key: 'lane', width: 110, render: (v) => <Tag>{v || 'unassigned'}</Tag> },
    { title: '标题', dataIndex: 'title', key: 'title', ellipsis: true },
    { title: '更新', dataIndex: 'updated_at', key: 'updated_at', width: 145, render: fmtTime },
    {
      title: '操作', key: 'act', width: 80,
      render: (_, r) => <Button size="small" onClick={() => openTicket(r.id)}>详情</Button>,
    },
  ]

  const ruleCols = [
    { title: '规则 ID', dataIndex: 'id', width: 140 },
    { title: '动作', dataIndex: 'action', width: 90, render: (v) => <Tag color="orange">{v}</Tag> },
    { title: '通道', dataIndex: 'lane', width: 110, render: (v) => <Tag>{v || '-'}</Tag> },
    { title: '匹配指纹', dataIndex: 'pattern', ellipsis: true, render: (v) => <Text code>{v}</Text> },
    { title: '备注/来源', dataIndex: 'note', ellipsis: true, render: (v) => v || '-' },
    { title: '创建', dataIndex: 'created_at', width: 145, render: fmtTime },
  ]

  const t = detail?.ticket
  return (
    <div data-testid="ops-inbox-root">
      <Card
        size="small"
        title={
          <Space wrap>
            <span>运维收件箱与闭环工作台</span>
            <Tag data-testid="ops-inbox-total">事件 {evTotal}</Tag>
            <Tag color="purple" data-testid="ops-tickets-total">工单 {tkTotal}</Tag>
            <Tag color={lanesMeta.worker_enabled ? 'green' : 'default'}>
              Sandbox Worker {lanesMeta.worker_enabled ? '已启用' : '关闭(503)'}
            </Tag>
            <Tag color={lanesMeta.llm_enabled ? 'blue' : 'default'}>
              Triage LLM {lanesMeta.llm_enabled ? '已启用' : '离线规则'}
            </Tag>
          </Space>
        }
        extra={
          <Space>
            <Button size="small" loading={busy} onClick={runWatchdog}>Watchdog 巡检</Button>
            <Button size="small" onClick={refreshAll} data-testid="ops-inbox-refresh">刷新</Button>
          </Space>
        }
      >
        {err ? <Alert type="error" message={err} showIcon style={{ marginBottom: 12 }} /> : null}
        {wdResult ? (() => {
          const stuckList = Array.isArray(wdResult.stuck) ? wdResult.stuck : []
          const blockedCnt = stuckList.filter((x) => x.ticket_blocked).length
          return (
            <Alert
              type="info"
              showIcon
              closable
              onClose={() => setWdResult(null)}
              style={{ marginBottom: 12 }}
              message={`Watchdog（${fmtTime(wdResult.checked_at)}）：超时 run ${stuckList.length} 个，阻塞工单 ${blockedCnt} 条`}
            />
          )
        })() : null}

        <Tabs
          activeKey={subTab}
          onChange={setSubTab}
          items={[
            {
              key: 'tickets',
              label: `工单池 (${tkTotal})`,
              children: (
                <>
                  <Space wrap style={{ marginBottom: 8 }}>
                    <Select
                      size="small" style={{ width: 140 }} value={tkState}
                      onChange={(v) => setTkState(v)}
                      options={[{ value: '', label: '全部状态' }, ...STATE_OPTIONS]}
                    />
                    <Select
                      size="small" style={{ width: 140 }} value={tkLane}
                      onChange={(v) => setTkLane(v)}
                      options={laneOptions}
                    />
                    <Button size="small" type="primary" onClick={() => loadTickets(1)}>查询</Button>
                  </Space>
                  <Table
                    rowKey="id" size="small" loading={tkLoading} columns={tkCols}
                    dataSource={tkRows}
                    pagination={{
                      current: tkPage, pageSize: PAGE, total: tkTotal,
                      onChange: (p) => loadTickets(p), size: 'small',
                    }}
                    locale={{ emptyText: '暂无工单' }}
                  />
                </>
              ),
            },
            {
              key: 'events',
              label: `运维事件 (${evTotal})`,
              children: (
                <>
                  <Space wrap style={{ marginBottom: 8 }}>
                    <Input
                      size="small" style={{ width: 150 }} placeholder="kind（如 api_error）"
                      value={evKind} onChange={(e) => setEvKind(e.target.value)}
                    />
                    <Input
                      size="small" style={{ width: 150 }} placeholder="category（如 http_5xx）"
                      value={evCategory} onChange={(e) => setEvCategory(e.target.value)}
                    />
                    <Button size="small" type="primary" onClick={() => loadEvents(1)}>查询</Button>
                  </Space>
                  <Table
                    rowKey="id" size="small" loading={evLoading} columns={evCols}
                    dataSource={evRows}
                    pagination={{
                      current: evPage, pageSize: PAGE, total: evTotal,
                      onChange: (p) => loadEvents(p), size: 'small',
                    }}
                    scroll={{ y: 420 }}
                    locale={{ emptyText: '暂无事件（仅记录 5xx 与运维事件）' }}
                  />
                </>
              ),
            },
            {
              key: 'rules',
              label: `抑制规则 (${rules.length})`,
              children: (
                <Table
                  rowKey="id" size="small" loading={rulesLoading} columns={ruleCols}
                  dataSource={rules} pagination={false}
                  locale={{ emptyText: '暂无抑制规则（可从 wontfix 工单沉淀）' }}
                />
              ),
            },
          ]}
        />
      </Card>

      <Drawer
        title={t ? `工单详情 · ${t.id}` : '工单详情'}
        width={680}
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        loading={detailLoading}
      >
        {t ? (
          <Space direction="vertical" style={{ width: '100%' }} size="middle">
            <Descriptions size="small" bordered column={2}>
              <Descriptions.Item label="状态">
                <Tag color={STATE_COLOR[t.state] || 'default'}>{t.state}</Tag>
              </Descriptions.Item>
              <Descriptions.Item label="通道">{t.lane || '—'}</Descriptions.Item>
              <Descriptions.Item label="标题" span={2}>{t.title}</Descriptions.Item>
              <Descriptions.Item label="指纹" span={2}>
                <Text code copyable>{t.fingerprint}</Text>
              </Descriptions.Item>
              <Descriptions.Item label="来源事件">{t.source_event_id || '—'}</Descriptions.Item>
              <Descriptions.Item label="更新时间">{fmtTime(t.updated_at)}</Descriptions.Item>
            </Descriptions>

            <Card size="small" title="分诊、采证与规则">
              <Space wrap>
                <Button
                  size="small" loading={busy}
                  onClick={() => postAction(`/api/admin/ops/tickets/${encodeURIComponent(t.id)}/evidence/collect`, '采集本地证据')}
                >
                  采证
                </Button>
                <Button
                  size="small" loading={busy}
                  onClick={() => postAction(`/api/admin/ops/tickets/${encodeURIComponent(t.id)}/triage`, '自动分类')}
                >
                  自动分类
                </Button>
                <Button
                  size="small" loading={busy}
                  onClick={() => postAction(`/api/admin/ops/tickets/${encodeURIComponent(t.id)}/approve-fix`, '审批修复')}
                >
                  审批修复
                </Button>
                <Button size="small" loading={busy} onClick={handleHandoff}>
                  生成数据交接包 (handoff@1)
                </Button>
                <Button
                  size="small" loading={busy}
                  onClick={() => postAction(`/api/admin/ops/tickets/${encodeURIComponent(t.id)}/preflight`, 'Worktree 预检')}
                >
                  Worktree 预检 (无Docker)
                </Button>
                <Button
                  size="small" loading={busy} disabled={t.state !== 'wontfix'}
                  onClick={handlePromoteRule}
                >
                  沉淀抑制规则 (wontfix)
                </Button>
              </Space>
            </Card>

            <Card size="small" title="状态流转">
              <Space wrap>
                <Select
                  size="small" style={{ width: 150 }} value={nextState || undefined}
                  placeholder="终态不可再流转"
                  disabled={!(ALLOWED_NEXT[t?.state] || []).length}
                  onChange={setNextState}
                  options={(ALLOWED_NEXT[t?.state] || []).map((s) => ({ value: s, label: s }))}
                />
                <Input
                  size="small" style={{ width: 260 }} placeholder="原因（终态必填 reason）"
                  disabled={!(ALLOWED_NEXT[t?.state] || []).length}
                  value={reason} onChange={(e) => setReason(e.target.value)}
                />
                <Button
                  size="small" type="primary" loading={busy}
                  disabled={!nextState || !(ALLOWED_NEXT[t?.state] || []).length}
                  onClick={handleTransition}
                >
                  执行流转
                </Button>
              </Space>
            </Card>

            <Card
              size="small"
              title={`沙箱修复运行 (${lanesMeta.worker_enabled ? '已启用' : '需 KAUYAN_OPS_WORKER_ENABLED=1'})`}
            >
              <Space direction="vertical" style={{ width: '100%' }}>
                <Input
                  size="small" placeholder="clean_clone 绝对路径（必须位于 KAUYAN_OPS_CLONE_ROOT 内）"
                  value={cleanClone} onChange={(e) => setCleanClone(e.target.value)}
                  disabled={!lanesMeta.worker_enabled}
                />
                <Space wrap>
                  <Space size={4}>
                    <Switch size="small" checked={fullGate} onChange={setFullGate} disabled={!lanesMeta.worker_enabled} />
                    <Text style={{ fontSize: 12 }}>full_gate</Text>
                  </Space>
                  <Space size={4}>
                    <Switch size="small" checked={negControl} onChange={setNegControl} disabled={!lanesMeta.worker_enabled} />
                    <Text style={{ fontSize: 12 }}>negative_control</Text>
                  </Space>
                  <Button
                    size="small" danger type="primary" loading={busy}
                    disabled={!lanesMeta.worker_enabled}
                    onClick={handleRunFix}
                  >
                    沙箱执行修复
                  </Button>
                </Space>
              </Space>
            </Card>

            {handoffJson ? (
              <Card size="small" title="handoff@1 交接载荷（只读生成）">
                <pre style={{ maxHeight: 220, overflow: 'auto', fontSize: 12, margin: 0 }}>
                  {JSON.stringify(handoffJson, null, 2)}
                </pre>
              </Card>
            ) : null}

            <Card size="small" title={`证据 (${(detail?.evidence || []).length})`}>
              {(detail?.evidence || []).map((ev) => {
                const href = safeHttpUrl(ev.ref)
                return (
                  <div key={ev.id} style={{ marginBottom: 8, borderBottom: '1px solid #f0f0f0', paddingBottom: 6 }}>
                    <Space size={6}>
                      <Tag>{ev.kind}</Tag>
                      {href
                        ? <a href={href} target="_blank" rel="noopener noreferrer">{ev.ref}</a>
                        : <Text type="secondary" style={{ fontSize: 12 }}>{ev.ref || '—'}</Text>}
                      <Text type="secondary" style={{ fontSize: 12 }}>{fmtTime(ev.created_at)}</Text>
                    </Space>
                    {ev.excerpt ? (
                      <pre style={{ fontSize: 12, margin: '4px 0 0', whiteSpace: 'pre-wrap' }}>
                        {ev.excerpt}
                      </pre>
                    ) : null}
                  </div>
                )
              })}
              {!(detail?.evidence || []).length ? <Text type="secondary">暂无证据</Text> : null}
            </Card>

            <Card size="small" title={`审计流水 (${(detail?.audit || []).length})`}>
              {(detail?.audit || []).map((a, idx) => (
                <div key={`${a.ts}-${a.action}-${idx}`} style={{ fontSize: 12, marginBottom: 4 }}>
                  <Text code>{fmtTime(a.ts)}</Text> · <b>{a.actor}</b> · {a.action}
                  {a.detail ? ` · ${a.detail}` : ''}
                </div>
              ))}
            </Card>
          </Space>
        ) : null}
      </Drawer>
    </div>
  )
}
