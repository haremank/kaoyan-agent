// R42/R43 管理控制台：概览 + 用户管理 + 邀请码管理（独立后台页面）。
// 数据全部来自同端口 /api/admin/*；token 只存 sessionStorage。
import React, { lazy, Suspense, useCallback, useEffect, useMemo, useState } from 'react'
import { Alert, Button, Card, Empty, Input, InputNumber, Modal, Popconfirm,
         Select, Space, Statistic, Table, Tabs, Tag, Typography, message } from 'antd'
import * as echarts from 'echarts/core'
import { BarChart } from 'echarts/charts'
import { GridComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import EChartsBox from './components/EChartsBox'
import ApiTab from './ApiTab'

echarts.use([BarChart, GridComponent, TooltipComponent, CanvasRenderer])
import { TOKEN_KEY, UNAUTH_EVENT, api, errText, fmtTime, formBody, num, pct,
         TIER_COLOR, TIER_LABEL } from './adminUtil'

const DataTab = lazy(() => import('./admin/w5tabs').then((m) => ({ default: m.DataTab })))
const CrawlTab = lazy(() => import('./admin/w5tabs').then((m) => ({ default: m.CrawlTab })))
const OpsInfra = lazy(() => import('./admin/w5tabs').then((m) => ({ default: m.OpsInfra })))
const OpsInboxTab = lazy(() => import('./admin/opsInbox').then((m) => ({ default: m.OpsInboxTab })))

const { Text, Title } = Typography
const PAGE = 30
const UPAGE = 50

function Login({ onDone }) {
  const [user, setUser] = useState('admin')
  const [pass, setPass] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  const submit = async (e) => {
    e.preventDefault()
    if (!user.trim() || !pass) { setErr('请输入账号与口令'); return }
    setBusy(true); setErr('')
    try {
      const d = await api('/api/admin/login', {
        method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({ username: user.trim(), password: pass }),
      })
      sessionStorage.setItem(TOKEN_KEY, d.token)
      onDone(d)
    } catch (e2) {
      setErr(errText(e2))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="ka-login">
      <form className="ka-login-card" onSubmit={submit}>
        <div className="ka-brand">▦</div>
        <Title level={3} style={{ margin: '10px 0 2px' }}>管理控制台</Title>
        <Text type="secondary">考研问答 · 服务后台（仅 Tailscale / 本机）</Text>
        <div className="ka-login-fields">
          <Input size="large" placeholder="管理账号" value={user}
                 autoComplete="username"
                 onChange={(e) => setUser(e.target.value)} />
          <Input.Password size="large" placeholder="管理口令" value={pass}
                          autoComplete="current-password"
                          onChange={(e) => setPass(e.target.value)} />
          {err ? <Alert type="error" showIcon message={err} /> : null}
          <Button type="primary" size="large" htmlType="submit" block
                  loading={busy}>登录</Button>
        </div>
      </form>
    </div>
  )
}

function Kpis({ s }) {
  const f = s.feedback || {}
  return (
    <div className="ka-kpis">
      <Card className="ka-kpi">
        <Statistic title="用户" value={s.users?.total || 0} />
        <div className="ka-sub">
          登录 {num(s.users?.logged_in)} · 匿名 {num(s.users?.anonymous)}
          {s.users?.ip ? ` · IP ${num(s.users.ip)}` : ''}
        </div>
      </Card>
      <Card className="ka-kpi">
        <Statistic title="账号" value={s.accounts?.total || 0} />
        <div className="ka-sub">
          正常 {num(s.accounts?.active)} · 停用 {num(s.accounts?.disabled)}
        </div>
      </Card>
      <Card className="ka-kpi">
        <Statistic title="会话" value={s.threads?.total || 0} />
        <div className="ka-sub">
          今日 +{num(s.threads?.today)} · 近 7 日 {num(s.threads?.last7)}
        </div>
      </Card>
      <Card className="ka-kpi">
        <Statistic title="消息" value={s.messages?.total || 0} />
        <div className="ka-sub">
          提问 {num(s.messages?.user)} · 回答 {num(s.messages?.assistant)}
        </div>
      </Card>
    </div>
  )
}

function Trend({ rows }) {
  const option = useMemo(() => ({
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    grid: { left: 36, right: 16, top: 18, bottom: 26 },
    xAxis: {
      type: 'category',
      data: rows.map((r) => r.date.slice(5)),
      axisLabel: { fontSize: 11, color: '#64748b' },
      axisLine: { lineStyle: { color: '#e2e8f0' } },
    },
    yAxis: {
      type: 'value',
      minInterval: 1,
      axisLabel: { fontSize: 11, color: '#64748b' },
      splitLine: { lineStyle: { color: '#f1f5f9' } },
    },
    series: [{
      name: '会话数',
      type: 'bar',
      data: rows.map((r) => r.threads),
      barMaxWidth: 26,
      itemStyle: { color: '#2563eb', borderRadius: [4, 4, 0, 0] },
    }],
  }), [rows])
  return (
    <Card title="近 14 日会话" className="ka-card">
      {rows.length ? (
        <EChartsBox echarts={echarts} option={option} notMerge style={{ width: '100%', height: 220 }} />
      ) : <Empty description="暂无会话趋势数据" />}
    </Card>
  )
}

function Schools({ rows }) {
  const max = Math.max(1, ...rows.map((r) => r.threads))
  return (
    <Card title="院校热度 Top 10" className="ka-card">
      {rows.length ? rows.map((r) => (
        <div className="ka-rank" key={r.school}>
          <div className="ka-rank-head">
            <span>{r.school}</span><b>{num(r.threads)}</b>
          </div>
          <div className="ka-rank-track">
            <div className="ka-rank-fill" style={{ width: `${(r.threads / max) * 100}%` }} />
          </div>
        </div>
      )) : <Empty description="暂无院校槽位数据" />}
    </Card>
  )
}

function Recent({ data, page, onPage, loading }) {
  const cols = [
    { title: '时间', dataIndex: 'updated_at', width: 108, render: fmtTime },
    {
      title: '身份', dataIndex: 'owner', width: 140,
      render: (o) => (
        <Space size={4}>
          <Tag color={o?.kind === '登录用户' ? 'blue' : 'default'}>{o?.kind}</Tag>
          <Text type="secondary" style={{ fontSize: 12 }}>{o?.label || ''}</Text>
        </Space>
      ),
    },
    { title: '问题', dataIndex: 'question', ellipsis: true,
      render: (q, r) => q || r.title || '—' },
    { title: '槽位', width: 190, render: (_, r) => {
      const bits = [r.school, r.major_code, r.year].filter(Boolean)
      return bits.length ? bits.join(' · ') : '—'
    } },
    { title: '轮数', dataIndex: 'messages', width: 70, align: 'right' },
  ]
  return (
    <Card title="最近会话" className="ka-card">
      <Table rowKey="thread_id" size="small" columns={cols} dataSource={data.items}
             scroll={{ x: 720 }} loading={loading} pagination={{
               current: page, pageSize: PAGE, total: data.total,
               showSizeChanger: false, onChange: onPage,
               showTotal: (t) => `共 ${num(t)} 个会话`,
             }} />
    </Card>
  )
}

function UsersTab({ refreshKey }) {
  const [rows, setRows] = useState([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [q, setQ] = useState('')
  const [loading, setLoading] = useState(false)
  const [temp, setTemp] = useState(null)      // {username, password}
  const [limitUser, setLimitUser] = useState(null)
  const [limMin, setLimMin] = useState(null)
  const [limDay, setLimDay] = useState(null)
  const [setPwdUser, setSetPwdUser] = useState(null) // {username, password, busy}
  const [err, setErr] = useState('')

  const load = useCallback(async (p = 1, query = q) => {
    setLoading(true); setErr('')
    try {
      const d = await api(`/api/admin/users?limit=${UPAGE}&offset=${(p - 1) * UPAGE}`
                          + `&q=${encodeURIComponent(query)}`)
      setRows(d.items); setTotal(d.total); setPage(p)
    } catch (e) { setErr(errText(e)) } finally { setLoading(false) }
  }, [q])

  useEffect(() => { load(1, '') }, [refreshKey]) // eslint-disable-line

  const patch = async (username, body) => {
    setErr('')
    try {
      await api(`/api/admin/users/${encodeURIComponent(username)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody(body),
      })
      message.success('已更新')
      load(page)
    } catch (e) { setErr(errText(e)) }
  }

  const reset = async (username) => {
    setErr('')
    try {
      const d = await api(`/api/admin/users/${encodeURIComponent(username)}/reset-password`,
                          { method: 'POST' })
      setTemp({ username, password: d.password })
      load(page)
    } catch (e) { setErr(errText(e)) }
  }

  const openLimits = (r) => {
    setLimitUser(r)
    setLimMin(r.limits?.ask_per_min ?? null)
    setLimDay(r.limits?.ask_per_day ?? null)
  }

  const saveLimits = async () => {
    if (!limitUser) return
    setErr('')
    try {
      await api(`/api/admin/users/${encodeURIComponent(limitUser.username)}/limits`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({ ask_per_min: limMin ?? '', ask_per_day: limDay ?? '' }),
      })
      message.success('已更新限流')
      setLimitUser(null)
      load(page)
    } catch (e) { setErr(errText(e)) }
  }

  const saveSetPwd = async () => {
    if (!setPwdUser || setPwdUser.busy) return
    setPwdUser((s) => s && { ...s, busy: true })
    setErr('')
    try {
      await api(`/api/admin/users/${encodeURIComponent(setPwdUser.username)}/password`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({ password: setPwdUser.password }),
      })
      message.success('密码已更新，该用户需用新密码重新登录')
      setSetPwdUser(null)
      load(page)
    } catch (e) {
      setPwdUser((s) => s && { ...s, busy: false })
      setErr(errText(e))
    }
  }

  const cols = [
    { title: '用户名', dataIndex: 'username', width: 190,
      render: (u, r) => (
        <Space size={5}>
          <b>{u}</b>
          {r.kind === 'legacy' ? <Tag>历史账号</Tag> : null}
        </Space>
      ) },
    { title: '等级', dataIndex: 'tier', width: 130,
      render: (tier, r) => r.kind === 'legacy' ? (
        <Tag color="gold">历史 · 普通</Tag>
      ) : (
        <Select size="small" value={tier || r.role} style={{ width: 104 }}
                options={[
                  { value: 'user', label: '普通用户' },
                  { value: 'vip', label: 'VIP' },
                  { value: 'admin', label: '管理员' },
                ]}
                onChange={(v) => patch(r.username, { role: v })} />
      ) },
    { title: '状态', dataIndex: 'status', width: 100,
      render: (s) => (
        <Tag color={s === 'active' ? 'green' : s === 'legacy' ? 'gold' : 'red'}>
          {s === 'active' ? '正常' : s === 'legacy' ? '历史' : '停用'}
        </Tag>
      ) },
    { title: '注册', dataIndex: 'created_at', width: 120, render: fmtTime },
    { title: '最近登录', dataIndex: 'last_login_at', width: 120, render: fmtTime },
    { title: '今日提问', dataIndex: 'asks_today', width: 88, align: 'right',
      render: (v) => num(v || 0) },
    { title: '会话', dataIndex: 'threads', width: 74, align: 'right' },
    { title: '消息', dataIndex: 'messages', width: 74, align: 'right' },
    {
      title: '操作', width: 260, render: (_, r) => (
        <Space size={6}>
          {r.status === 'active' ? (
            <Button size="small" danger
                    onClick={() => patch(r.username, { status: 'disabled' })}>禁用</Button>
          ) : r.status === 'disabled' ? (
            <Button size="small"
                    onClick={() => patch(r.username, { status: 'active' })}>启用</Button>
          ) : null}
          <Button size="small" onClick={() => openLimits(r)}>限流</Button>
          <Button size="small" onClick={() => reset(r.username)}>
            {r.kind === 'legacy' ? '启用并设密码' : '重置密码'}
          </Button>
          <Button size="small" type="primary" ghost
                  onClick={() => setSetPwdUser({ username: r.username, password: '', busy: false })}>
            改密码
          </Button>
        </Space>
      ),
    },
  ]

  return (
    <>
      {err ? <Alert type="error" showIcon message={err} style={{ marginBottom: 10 }} /> : null}
      <Card className="ka-card">
        <div className="ka-toolbar">
          <Input.Search placeholder="搜索用户名" allowClear value={q}
                        onChange={(e) => setQ(e.target.value)}
                        onSearch={(v) => load(1, v)} style={{ maxWidth: 280 }} />
          <Text type="secondary" style={{ fontSize: 12 }}>
            共 {num(total)} 个身份（含历史 u: 名称）；管理员等级只影响限流，
            不授予管理台权限
          </Text>
        </div>
        <Table rowKey="username" size="small" columns={cols} dataSource={rows}
               loading={loading} scroll={{ x: 1000 }} pagination={{
                 current: page, pageSize: UPAGE, total,
                 showSizeChanger: false, onChange: (p) => load(p),
                 showTotal: (t) => `共 ${num(t)} 个`,
               }} />
      </Card>
      <Modal open={!!setPwdUser} onCancel={() => setSetPwdUser(null)}
             onOk={saveSetPwd} okText="保存" cancelText="取消"
             confirmLoading={Boolean(setPwdUser?.busy)} destroyOnClose
             title={`改密码 · ${setPwdUser?.username || ''}`}>
        <p style={{ color: '#8b93a7', fontSize: 12 }}>
          直接为该账号设置一个新密码（8–128 位）。保存后该用户所有已登录设备立即失效，需用新密码重新登录。
        </p>
        <Input.Password placeholder="新密码（8–128 位）" autoComplete="new-password"
                        value={setPwdUser?.password || ''}
                        onChange={(e) => setSetPwdUser((s) => s && { ...s, password: e.target.value })} />
        <p style={{ color: '#8b93a7', fontSize: 12, marginTop: 8 }}>
          密码只以 argon2id 哈希落库，管理台与日志都不留存明文。
        </p>
      </Modal>
      <Modal open={!!temp} title="临时密码（只显示一次）"
             onCancel={() => setTemp(null)} footer={[
               <Button key="c" onClick={() => {
                 navigator.clipboard?.writeText(temp?.password || '')
                 message.success('已复制')
               }}>复制密码</Button>,
               <Button key="ok" type="primary" onClick={() => setTemp(null)}>我已保存</Button>,
             ]}>
        <p>账号 <b>{temp?.username}</b> 的临时密码：</p>
        <Input readOnly value={temp?.password || ''} />
        <p style={{ color: '#8b93a7', fontSize: 12, marginTop: 8 }}>
          请通过安全渠道转交用户，并要求登录后立即修改；关闭后无法再次查看。
        </p>
      </Modal>
      <Modal open={!!limitUser} onCancel={() => setLimitUser(null)}
             onOk={saveLimits} okText="保存" title={`限流 · ${limitUser?.username || ''}`}>
        <p style={{ color: '#8b93a7', fontSize: 12 }}>
          留空 = 继承该等级默认；填 0 = 不限。分钟窗口重启即清零，每日计数持久化。
        </p>
        <div className="ka-form">
          <label>每分钟提问上限</label>
          <InputNumber min={0} max={100000} value={limMin} onChange={setLimMin}
                       placeholder="继承等级" style={{ width: 200 }} />
          <label>每日提问上限</label>
          <InputNumber min={0} max={100000} value={limDay} onChange={setLimDay}
                       placeholder="继承等级" style={{ width: 200 }} />
          <Text type="secondary" style={{ fontSize: 12 }}>
            当前等级：{TIER_LABEL[limitUser?.tier] || '普通用户'}
            {limitUser?.limits?.ask_per_min != null
              ? ` · 已有覆盖 ${limitUser.limits.ask_per_min}/分钟`
              : ' · 未设置覆盖'}
          </Text>
        </div>
      </Modal>
    </>
  )
}

function InvitesTab({ refreshKey }) {
  const [rows, setRows] = useState([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [loading, setLoading] = useState(false)
  const [open, setOpen] = useState(false)
  const [note, setNote] = useState('')
  const [maxUses, setMaxUses] = useState(1)
  const [days, setDays] = useState(0)
  const [created, setCreated] = useState('')
  const [err, setErr] = useState('')

  const load = useCallback(async (p = 1) => {
    setLoading(true); setErr('')
    try {
      const d = await api(`/api/admin/invites?limit=100&offset=${(p - 1) * 100}`)
      setRows(d.items); setTotal(d.total); setPage(p)
    } catch (e) { setErr(errText(e)) } finally { setLoading(false) }
  }, [])

  useEffect(() => { load(1) }, [refreshKey]) // eslint-disable-line

  const create = async () => {
    setErr('')
    try {
      const d = await api('/api/admin/invites', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({ note, max_uses: maxUses, expires_days: days }),
      })
      setCreated(d.code); setOpen(false); setNote(''); setMaxUses(1); setDays(0)
      load(1)
    } catch (e) { setErr(errText(e)) }
  }

  const revoke = async (id) => {
    setErr('')
    try {
      await api(`/api/admin/invites/${id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({ active: 0 }),
      })
      message.success('已吊销')
      load(page)
    } catch (e) { setErr(errText(e)) }
  }

  const cols = [
    { title: 'ID', dataIndex: 'id', width: 60 },
    { title: '备注', dataIndex: 'note', ellipsis: true,
      render: (v) => v || '—' },
    { title: '邀请码', dataIndex: 'code', width: 210,
      render: (v) => v ? (
        <Space size={4}>
          <code style={{ fontSize: 13 }}>{v}</code>
          <Button size="small" type="link" onClick={() => {
            navigator.clipboard?.writeText(v)
            message.success('已复制')
          }}>复制</Button>
        </Space>
      ) : <Text type="secondary">旧码不可恢复</Text> },
    { title: '配额', width: 90, align: 'right',
      render: (_, r) => `${r.used_count}/${r.max_uses}` },
    { title: '有效期', dataIndex: 'expires_at', width: 120,
      render: (v) => v ? fmtTime(v) : '永久' },
    { title: '状态', dataIndex: 'active', width: 80,
      render: (v) => <Tag color={v ? 'green' : 'default'}>{v ? '可用' : '已吊销'}</Tag> },
    { title: '创建', dataIndex: 'created_at', width: 120, render: fmtTime },
    { title: '操作', width: 90, render: (_, r) => (
      r.active ? (
        <Popconfirm title="吊销后无法再用于注册，确定？" onConfirm={() => revoke(r.id)}>
          <Button size="small" danger>吊销</Button>
        </Popconfirm>
      ) : null
    ) },
  ]

  return (
    <>
      {err ? <Alert type="error" showIcon message={err} style={{ marginBottom: 10 }} /> : null}
      <Card className="ka-card">
        <div className="ka-toolbar">
          <Button type="primary" onClick={() => setOpen(true)}>生成邀请码</Button>
          <Text type="secondary" style={{ fontSize: 12 }}>
            邀请码可在列表中随时查看/复制；注册时原子扣减配额
          </Text>
        </div>
        <Table rowKey="id" size="small" columns={cols} dataSource={rows}
               loading={loading} scroll={{ x: 860 }} pagination={{
                 current: page, pageSize: 100, total, showSizeChanger: false,
                 onChange: (p) => load(p), showTotal: (t) => `共 ${num(t)} 个`,
               }} />
      </Card>
      <Modal open={open} title="生成邀请码" onCancel={() => setOpen(false)}
             onOk={create} okText="生成">
        <div className="ka-form">
          <label>备注（给谁/用途）</label>
          <Input value={note} onChange={(e) => setNote(e.target.value)}
                 placeholder="如：内测群 10 人" maxLength={200} />
          <label>可用次数</label>
          <InputNumber min={1} max={1000} value={maxUses}
                       onChange={(v) => setMaxUses(v || 1)} style={{ width: 160 }} />
          <label>有效期（天，0=永久）</label>
          <InputNumber min={0} max={3650} value={days}
                       onChange={(v) => setDays(v || 0)} style={{ width: 160 }} />
        </div>
      </Modal>
      <Modal open={!!created} title="邀请码已生成"
             onCancel={() => setCreated('')} footer={[
               <Button key="c" onClick={() => {
                 navigator.clipboard?.writeText(created)
                 message.success('已复制')
               }}>复制</Button>,
               <Button key="ok" type="primary" onClick={() => setCreated('')}>我已保存</Button>,
             ]}>
        <p>把这个码发给用户，注册时填写：</p>
        <Input readOnly value={created} style={{ fontSize: 18, letterSpacing: 1 }} />
        <p style={{ color: '#8b93a7', fontSize: 12, marginTop: 8 }}>
          列表里可随时再次查看/复制；吊销/用量也在列表里管理。
        </p>
      </Modal>
    </>
  )
}

// 外部搜索服务设置：知乎通道已按渠道黑名单下线（2026-12-16 清理死配置）。
// 保留页签壳，仅提示；后端 /api/admin/settings/search 读写均已撤回。
function SearchTab() {
  return (
    <Card className="ka-card" title="外部搜索服务" style={{ maxWidth: 720 }}>
      <Alert type="info" showIcon
             message="知乎通道已按渠道黑名单停用"
             description="该渠道不再接入，相关开关与 key 管理入口已移除；问答检索只走已备案的合规渠道。"
             style={{ marginBottom: 12 }} />
      <Text type="secondary" style={{ fontSize: 12 }}>
        派发序：本机中转站 → Tavily（默认关）→ Bing。
      </Text>
    </Card>
  )
}

// ---------- W3：纠错工单队列 + 运营看板（PLAN-KAOYAN-W3TICKET-20261129-01） ----------
const FB_STATUS_COLOR = { open: 'orange', resolved: 'green', wontfix: 'default' }
const FB_TYPE_LABEL = { data_error: '数据错误', missing_data: '数据缺口',
                        citation_bad: '引用可疑', other: '其他' }
const FB_TYPES = ['data_error', 'missing_data', 'citation_bad', 'other']

function FeedbackTab({ refreshKey }) {
  const [rows, setRows] = useState([])
  const [total, setTotal] = useState(0)
  const [openCount, setOpenCount] = useState(0)
  const [page, setPage] = useState(1)
  const [status, setStatus] = useState('open')
  const [fbType, setFbType] = useState('')
  const [loading, setLoading] = useState(false)
  const [err, setErr] = useState('')
  const [resolveOne, setResolveOne] = useState(null)   // {id, status}
  const [release, setRelease] = useState('')
  const [busy, setBusy] = useState(false)
  const [surveyOv, setSurveyOv] = useState(null)

  const load = useCallback(async (p = 1, st = status, ft = fbType) => {
    setLoading(true); setErr('')
    try {
      const qs = `status=${encodeURIComponent(st)}&fb_type=${encodeURIComponent(ft)}`
      const [d, sv] = await Promise.all([
        api(`/api/admin/feedback?${qs}&limit=${PAGE}&offset=${(p - 1) * PAGE}`),
        api('/api/admin/survey/overview').catch(() => null),
      ])
      setRows(d.items || []); setTotal(d.total || 0)
      setOpenCount(d.open_count || 0); setPage(p)
      if (sv) setSurveyOv(sv)
    } catch (e) { setErr(errText(e)) } finally { setLoading(false) }
  }, [status, fbType])

  useEffect(() => { load(1) }, [refreshKey]) // eslint-disable-line

  const doResolve = async () => {
    if (!resolveOne) return
    setBusy(true)
    try {
      await api(`/api/admin/feedback/${resolveOne.id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({ status: resolveOne.status, resolved_release: release }),
      })
      message.success('工单状态已更新')
      setResolveOne(null); setRelease(''); load(page)
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const cols = [
    { title: 'ID', dataIndex: 'id', width: 60 },
    { title: '时间', dataIndex: 'ts', width: 120, render: fmtTime },
    { title: '类型', dataIndex: 'fb_type', width: 90,
      render: (v) => <Tag>{FB_TYPE_LABEL[v] || v}</Tag> },
    { title: '评分', dataIndex: 'rating', width: 60,
      render: (v) => (v > 0 ? '👍' : v < 0 ? '👎' : '—') },
    { title: '定位', key: 'loc', width: 200,
      render: (_, r) => {
        const bits = [r.school, r.major_code, r.year].filter(Boolean)
        return bits.length ? bits.join(' / ') : '—'
      } },
    { title: '内容', key: 'body', ellipsis: true,
      render: (_, r) => (
        <div style={{ fontSize: 12 }}>
          {r.comment ? <div>{r.comment}</div> : null}
          {r.question ? <Text type="secondary">问：{r.question}</Text> : null}
        </div>
      ) },
    { title: '用户', dataIndex: 'owner', width: 110 },
    { title: '状态', dataIndex: 'status', width: 90,
      render: (v) => <Tag color={FB_STATUS_COLOR[v] || 'default'}>{v}</Tag> },
    { title: '修复版本', dataIndex: 'resolved_release', width: 130,
      render: (v) => v || '—' },
    { title: '操作', key: 'op', width: 150,
      render: (_, r) => r.status === 'open' ? (
        <Space size={4}>
          <Button size="small" type="primary" onClick={
            () => { setResolveOne({ id: r.id, status: 'resolved' }); setRelease('') }
          }>修复</Button>
          <Button size="small" onClick={
            () => { setResolveOne({ id: r.id, status: 'wontfix' }); setRelease('') }
          }>不修</Button>
        </Space>
      ) : (r.resolved_at ? <Text type="secondary" style={{ fontSize: 12 }}>{fmtTime(r.resolved_at)}</Text> : '—') },
  ]

  return (
    <>
      {err ? <Alert type="error" showIcon message={err} style={{ marginBottom: 12 }} /> : null}
      {surveyOv && (
        <Card size="small" style={{ marginBottom: 12 }} title={
          <Space wrap>
            <span>有奖问卷回收汇总 ({surveyOv.campaign_id})</span>
            <Tag color="blue">回收 {num(surveyOv.total)} 份</Tag>
            <Tag color="green">已发提额 {num(surveyOv.rewards_granted)} 人 (+30/日)</Tag>
          </Space>
        }>
          <Space wrap size={6} style={{ marginBottom: 6 }}>
            {Object.entries(surveyOv.stages || {}).map(([k, v]) => (
              <Tag key={k}>{k}: {v}</Tag>
            ))}
          </Space>
          {(surveyOv.clues || []).length > 0 && (
            <div style={{ fontSize: 12, color: '#555' }}>
              最近数据线索/建议：
              {surveyOv.clues.slice(0, 5).map((cl, i) => (
                <div key={i}>• <b>{cl.school || '建议'}</b>：{cl.detail || cl.suggestion}</div>
              ))}
            </div>
          )}
        </Card>
      )}
      <Space style={{ marginBottom: 12 }} wrap>
        <Select value={status} style={{ width: 120 }}
          onChange={(v) => { setStatus(v); load(1, v, fbType) }}
          options={[{ value: 'open' }, { value: 'resolved' },
                    { value: 'wontfix' }, { value: '', label: '全部状态' }]} />
        <Select value={fbType} style={{ width: 120 }}
          onChange={(v) => { setFbType(v); load(1, status, v) }}
          options={[{ value: '', label: '全部类型' },
                    ...FB_TYPES.map((t) => ({ value: t, label: FB_TYPE_LABEL[t] }))]} />
        <Text type="secondary">待处理 {num(openCount)} / 共 {num(total)}</Text>
      </Space>
      <Table rowKey="id" size="small" columns={cols} dataSource={rows}
        loading={loading} pagination={{
          current: page, pageSize: PAGE, total,
          onChange: (p) => load(p), showSizeChanger: false }} />
      <Modal open={!!resolveOne} title={
        resolveOne?.status === 'resolved' ? '标记为已修复' : '标记为不修（wontfix）'}
        onOk={doResolve} confirmLoading={busy}
        onCancel={() => setResolveOne(null)} okText="确认" cancelText="取消">
        {resolveOne?.status === 'resolved' ? (
          <>
            <Text type="secondary" style={{ fontSize: 12 }}>
              填写修复所在的 catalog release 名（如 catalog_release_20261129），
              与跨仓纠错 SOP 的回填闭环对齐；可留空。
            </Text>
            <Input style={{ marginTop: 8 }} value={release}
              onChange={(e) => setRelease(e.target.value)}
              placeholder="catalog_release_YYYYMMDD" />
          </>
        ) : (
          <Text>确认不修该工单？将记录 wontfix 与操作审计。</Text>
        )}
      </Modal>
    </>
  )
}

function OpsTab({ refreshKey }) {
  const [daily, setDaily] = useState([])
  const [cost, setCost] = useState([])
  const [hot, setHot] = useState([])
  const [openFeedback, setOpenFeedback] = useState(0)
  const [err, setErr] = useState('')
  const [loading, setLoading] = useState(false)

  const load = useCallback(async () => {
    setLoading(true); setErr('')
    try {
      const [m, h] = await Promise.all([
        api('/api/admin/ops-metrics?days=14'),
        api('/api/admin/hotspots?days=30&limit=15'),
      ])
      setDaily(m.daily || []); setCost(m.cost || [])
      setOpenFeedback(m.open_feedback || 0); setHot(h.items || [])
    } catch (e) { setErr(errText(e)) } finally { setLoading(false) }
  }, [])

  useEffect(() => { load() }, [refreshKey]) // eslint-disable-line

  const dayCols = [
    { title: '日期', dataIndex: 'day', width: 100 },
    { title: 'ok', dataIndex: 'ok', width: 60 },
    { title: '无数据', dataIndex: 'no_data', width: 70 },
    { title: '拒答', dataIndex: 'rejected', width: 60 },
    { title: '错误', dataIndex: 'error', width: 60 },
    { title: '限流', dataIndex: 'limited', width: 60 },
    { title: '≤1s', key: 'le1', width: 60, render: (_, r) => r.lat_buckets?.le_1s ?? 0 },
    { title: '≤3s', key: 'le3', width: 60, render: (_, r) => r.lat_buckets?.le_3s ?? 0 },
    { title: '≤5s', key: 'le5', width: 60, render: (_, r) => r.lat_buckets?.le_5s ?? 0 },
    { title: '≤10s', key: 'le10', width: 60, render: (_, r) => r.lat_buckets?.le_10s ?? 0 },
    { title: '>10s', key: 'gt10', width: 60, render: (_, r) => r.lat_buckets?.gt_10s ?? 0 },
  ]

  const costCols = [
    { title: '模型', dataIndex: 'model', width: 160 },
    { title: '阶段', dataIndex: 'stage', width: 90 },
    { title: '调用', dataIndex: 'calls', width: 70 },
    { title: 'prompt tok', dataIndex: 'prompt_tokens', width: 100, render: num },
    { title: 'completion tok', dataIndex: 'completion_tokens', width: 110, render: num },
    { title: '估算成本(分)', key: 'cost', width: 110,
      render: (_, r) => r.priced ? `${r.est_cost_fen_priced}` :
        <Text type="secondary" style={{ fontSize: 12 }}>unpriced</Text> },
    { title: '口径', dataIndex: 'usage_source', width: 80 },
  ]

  const hotCols = [
    { title: '校名', dataIndex: 'school', width: 160 },
    { title: '专业码', dataIndex: 'major_code', width: 90, render: (v) => v || '—' },
    { title: '年份', dataIndex: 'year', width: 70, render: (v) => v || '—' },
    { title: '缺口类型', dataIndex: 'miss_reason', width: 130 },
    { title: '次数', dataIndex: 'hits', width: 70 },
    { title: '独立问题', dataIndex: 'uniq_queries', width: 80 },
    { title: '最近', dataIndex: 'last_seen', width: 130, render: fmtTime },
    { title: '样例问题', dataIndex: 'sample_q', ellipsis: true },
  ]

  return (
    <>
      {err ? <Alert type="error" showIcon message={err} style={{ marginBottom: 12 }} /> : null}
      <Card size="small" className="ka-card" title={
        <Space>近 14 天问答汇总{openFeedback > 0 ? (
          <Tag color="orange">待处理工单 {openFeedback}</Tag>) : null}</Space>}>
        <Table rowKey="day" size="small" columns={dayCols} dataSource={daily}
          loading={loading} pagination={false} />
        <Text type="secondary" style={{ fontSize: 12 }}>
          口径：JSON+SSE 双路 /api/ask；限流请求不进延迟直方图；日按 UTC+8。
        </Text>
      </Card>
      <Card size="small" className="ka-card" title="近 14 天成本账本（视图层单价折算）"
        style={{ marginTop: 12 }}>
        <Table rowKey={(r) => `${r.model}/${r.stage}/${r.usage_source}`} size="small"
          columns={costCols} dataSource={cost} pagination={false} />
        <Text type="secondary" style={{ fontSize: 12 }}>
          单价表未配置的模型诚实标 unpriced（KAUYAN_PRICE_TABLE env 可配）；
          折算只在看板视图层，不回写账本。
        </Text>
      </Card>
      <Card size="small" className="ka-card" title="近 30 天缺口热点榜" style={{ marginTop: 12 }}>
        <Table rowKey={(r) => `${r.school}/${r.major_code}/${r.year}/${r.miss_reason}`}
          size="small" columns={hotCols} dataSource={hot} pagination={false} />
      </Card>
    </>
  )
}

function Overview({ refreshKey }) {
  const [stats, setStats] = useState(null)
  const [recent, setRecent] = useState({ total: 0, items: [] })
  const [page, setPage] = useState(1)
  const [loading, setLoading] = useState(false)
  const [err, setErr] = useState('')

  const load = useCallback(async (p = 1) => {
    setLoading(true); setErr('')
    try {
      const [s, r] = await Promise.all([
        api('/api/admin/stats?days=14'),
        api(`/api/admin/threads?limit=${PAGE}&offset=${(p - 1) * PAGE}`),
      ])
      setStats(s); setRecent(r); setPage(p)
    } catch (e) { setErr(errText(e)) } finally { setLoading(false) }
  }, [])

  useEffect(() => { load(1) }, [refreshKey]) // eslint-disable-line

  if (!stats) return <Card loading />
  return (
    <>
      {err ? <Alert type="error" showIcon message={err} style={{ marginBottom: 12 }} /> : null}
      <Kpis s={stats} />
      <Trend rows={stats.trend || []} />
      <div className="ka-two">
        <Schools rows={stats.schools || []} />
        <Card className="ka-card ka-notes">
          <div className="ka-note"><b>{num(stats.feedback?.total)}</b><span>反馈（赞 {num(stats.feedback?.up)} / 踩 {num(stats.feedback?.down)}）</span></div>
          <div className="ka-note"><b>{pct(stats.feedback?.positive_rate)}</b><span>反馈好评率</span></div>
          <div className="ka-note"><b>{num(stats.shares?.total)}</b><span>分享链接</span></div>
          <div className="ka-note"><b>{num(stats.threads?.last30)}</b><span>近 30 日会话</span></div>
          <Text type="secondary" style={{ fontSize: 12 }}>
            口径：用户按 owner 去重；会话/消息为库内行数；统计日按 UTC+8。
          </Text>
        </Card>
      </div>
      <Recent data={recent} page={page} onPage={(p) => load(p)} loading={loading} />
    </>
  )
}

export default function AdminPage() {
  const [authed, setAuthed] = useState(!!sessionStorage.getItem(TOKEN_KEY))
  const [tab, setTab] = useState('overview')
  const [refresh, setRefresh] = useState(0)

  // 审核 F06：任意 API 401 统一回退登录页；挂载时用 whoami 校验既有会话。
  useEffect(() => {
    const onUnauth = () => setAuthed(false)
    window.addEventListener(UNAUTH_EVENT, onUnauth)
    return () => window.removeEventListener(UNAUTH_EVENT, onUnauth)
  }, [])
  useEffect(() => {
    if (!authed) return
    api('/api/admin/whoami').catch(() => {})
  }, [authed])

  if (!authed) return <Login onDone={() => setAuthed(true)} />

  return (
    <div className="ka-wrap">
      <header className="ka-top">
        <div>
          <div className="ka-title">▦ 管理控制台</div>
          <Text type="secondary" style={{ fontSize: 12 }}>
            用户 / 邀请码 / 限流 / API 池 · 仅 Tailscale 或本机
          </Text>
        </div>
        <Space>
          <Button onClick={() => setRefresh((x) => x + 1)}>刷新</Button>
          <Button onClick={() => {
            sessionStorage.removeItem(TOKEN_KEY)
            setAuthed(false)
          }}>退出</Button>
        </Space>
      </header>

      <Tabs className="ka-tabs" activeKey={tab} onChange={setTab} items={[
        { key: 'overview', label: '概览', children: <Overview refreshKey={refresh} /> },
        { key: 'users', label: '用户', children: <UsersTab refreshKey={refresh} /> },
        { key: 'invites', label: '邀请码', children: <InvitesTab refreshKey={refresh} /> },
        { key: 'api', label: 'API 管理', children: <ApiTab refreshKey={refresh} /> },
        { key: 'data', label: '数据中台', children: <Suspense fallback={<div style={{ padding: 24 }}>加载数据中台…</div>}><DataTab refreshKey={refresh} /></Suspense> },
        { key: 'crawl', label: '爬取监控', children: <Suspense fallback={<div style={{ padding: 24 }}>加载爬取监控…</div>}><CrawlTab refreshKey={refresh} /></Suspense> },
        { key: 'feedback', label: '纠错工单', children: <FeedbackTab refreshKey={refresh} /> },
        { key: 'opsinbox', label: '运维事件', children: <Suspense fallback={<div style={{ padding: 24 }}>加载运维事件…</div>}><OpsInboxTab refreshKey={refresh} /></Suspense> },
        { key: 'ops', label: '运营', children: <><OpsTab refreshKey={refresh} /><Suspense fallback={null}><OpsInfra refreshKey={refresh} /></Suspense></> },
        { key: 'search', label: '搜索服务', children: <SearchTab /> },
      ]} />
    </div>
  )
}
