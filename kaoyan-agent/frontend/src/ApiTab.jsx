// R45 API 管理：分级限流 + 上游 API 池（Key 掩码，永不回明文）。
import React, { useCallback, useEffect, useState } from 'react'
import { Alert, Button, Card, Input, InputNumber, Modal, Popconfirm, Space,
         Statistic, Switch, Table, Tag, Tooltip, Typography, message } from 'antd'
import { api, errText, fmtTime, formBody, num, TIER_COLOR, TIER_LABEL } from './adminUtil'

const { Text } = Typography

const blank = {
  name: '', base_url: '', model: '', api_key: '',
  priority: 100, weight: 1, enabled: 1, note: '',
}

export default function ApiTab({ refreshKey }) {
  const [cfg, setCfg] = useState(null)
  const [pool, setPool] = useState({ items: [] })
  const [tiers, setTiers] = useState([])
  const [enabled, setEnabled] = useState(true)
  const [gMin, setGMin] = useState(300)
  const [gDay, setGDay] = useState(30000)
  const [ggAsk, setGgAsk] = useState(500)
  const [ggTokens, setGgTokens] = useState(1000000)
  const [ipSoft, setIpSoft] = useState(180)
  const [editing, setEditing] = useState(null)
  const [loading, setLoading] = useState(false)
  const [err, setErr] = useState('')

  const load = useCallback(async () => {
    setLoading(true); setErr('')
    try {
      const [l, p] = await Promise.all([
        api('/api/admin/limits'), api('/api/admin/api-pool'),
      ])
      setCfg(l); setPool(p); setTiers(l.tiers || [])
      setEnabled(!!l.enabled)
      setGMin(l.global?.ask_per_min ?? 300)
      setGDay(l.global?.ask_per_day ?? 30000)
      setGgAsk(l.guest_global?.ask_per_day ?? 500)
      setGgTokens(l.guest_global?.tokens_per_day ?? 1000000)
      setIpSoft(l.ip?.soft_day ?? 180)
    } catch (e) { setErr(errText(e)) } finally { setLoading(false) }
  }, [])

  useEffect(() => { load() }, [refreshKey, load]) // eslint-disable-line

  const saveGlobal = async () => {
    setErr('')
    try {
      await api('/api/admin/limits', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({ ask_per_min: gMin ?? 0, ask_per_day: gDay ?? 0,
                         enabled: enabled ? '1' : '0' }),
      })
      message.success('全局限额已保存')
      load()
    } catch (e) { setErr(errText(e)) }
  }

  const saveGuest = async () => {
    setErr('')
    try {
      await api('/api/admin/limits/guest', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({
          ask_per_day: ggAsk ?? 0,
          tokens_per_day: ggTokens ?? 0,
          ip_soft_day: ipSoft ?? 0,
        }),
      })
      message.success('游客全局预算已保存')
      load()
    } catch (e) { setErr(errText(e)) }
  }

  const saveTier = async (row) => {
    setErr('')
    try {
      await api(`/api/admin/limits/tiers/${row.tier}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({ ask_per_min: row.ask_per_min,
                         ask_per_day: row.ask_per_day }),
      })
      message.success(`${TIER_LABEL[row.tier]}限额已保存`)
      load()
    } catch (e) { setErr(errText(e)) }
  }

  const editTier = (tier, key, value) => {
    setTiers((rows) => rows.map((r) => (
      r.tier === tier ? { ...r, [key]: value } : r)))
  }

  const openNew = () => setEditing({ ...blank })
  const openEdit = (item) => setEditing({ ...item, api_key: '' })

  const saveChannel = async () => {
    if (!editing) return
    setErr('')
    const body = {
      name: editing.name, base_url: editing.base_url, model: editing.model,
      priority: editing.priority, weight: editing.weight,
      enabled: editing.enabled ? 1 : 0, note: editing.note || '',
    }
    try {
      if (editing.id) {
        if ((editing.api_key || '').trim()) body.api_key = editing.api_key
        await api(`/api/admin/api-pool/${editing.id}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
          body: formBody(body),
        })
        message.success('通道已更新')
      } else {
        body.api_key = editing.api_key
        await api('/api/admin/api-pool', {
          method: 'POST',
          headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
          body: formBody(body),
        })
        message.success('通道已添加')
      }
      setEditing(null)
      load()
    } catch (e) { setErr(errText(e)) }
  }

  const toggle = async (item) => {
    setErr('')
    try {
      await api(`/api/admin/api-pool/${item.id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody({ enabled: item.enabled ? 0 : 1 }),
      })
      load()
    } catch (e) { setErr(errText(e)) }
  }

  const remove = async (item) => {
    setErr('')
    try {
      await api(`/api/admin/api-pool/${item.id}`, { method: 'DELETE' })
      message.success('通道已删除')
      load()
    } catch (e) { setErr(errText(e)) }
  }

  const test = async (item) => {
    setErr('')
    try {
      const r = await api(`/api/admin/api-pool/${item.id}/test`, { method: 'POST' })
      if (r.ok) message.success(`连通正常 · ${r.latency_ms}ms`)
      else message.error(`连通失败 · HTTP ${r.status || '—'} · ${r.error || ''}`)
    } catch (e) { setErr(errText(e)) }
  }

  const tierCols = [
    { title: '等级', dataIndex: 'tier', width: 110,
      render: (t) => <Tag color={TIER_COLOR[t]}>{TIER_LABEL[t] || t}</Tag> },
    { title: '每分钟提问（0=不限）', width: 210,
      render: (_, r) => (
        <InputNumber min={0} max={100000} value={r.ask_per_min}
                     onChange={(v) => editTier(r.tier, 'ask_per_min', v ?? 0)}
                     style={{ width: 150 }} />
      ) },
    { title: '每日提问（0=不限）', width: 210,
      render: (_, r) => (
        <InputNumber min={0} max={100000} value={r.ask_per_day}
                     onChange={(v) => editTier(r.tier, 'ask_per_day', v ?? 0)}
                     style={{ width: 150 }} />
      ) },
    { title: '操作', width: 90,
      render: (_, r) => <Button size="small" type="primary" ghost
                                onClick={() => saveTier(r)}>保存</Button> },
  ]

  const poolCols = [
    { title: '通道', dataIndex: 'name', width: 150,
      render: (v, r) => (
        <Space size={5}>
          <b>{v}</b>
          {r.source === 'env' ? <Tag>环境</Tag> : null}
        </Space>
      ) },
    { title: '地址 / 模型', dataIndex: 'base_url',
      render: (v, r) => (
        <div style={{ lineHeight: 1.5 }}>
          <div style={{ fontSize: 12, wordBreak: 'break-all' }}>{v}</div>
          <Text type="secondary" style={{ fontSize: 12 }}>{r.model}</Text>
        </div>
      ) },
    { title: 'Key', dataIndex: 'key_hint', width: 105,
      render: (v, r) => <Text code>{v || '—'}</Text> },
    { title: '优先级 / 权重', width: 110, align: 'center',
      render: (_, r) => `${r.priority} / ${r.weight}` },
    { title: '状态', dataIndex: 'enabled', width: 90,
      render: (v, r) => r.editable ? (
        <Switch size="small" checked={!!v} onChange={() => toggle(r)} />
      ) : <Tag color="green">兜底</Tag> },
    { title: '健康', dataIndex: 'fail_count', width: 150,
      render: (v, r) => (
        <Tooltip title={r.last_error || '无错误记录'}>
          <Space size={4}>
            <Tag color={v ? 'red' : 'green'}>{v ? `失败 ${v}` : '正常'}</Tag>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {r.last_ok_at ? fmtTime(r.last_ok_at) : '未探测'}
            </Text>
          </Space>
        </Tooltip>
      ) },
    { title: '操作', width: 190, render: (_, r) => r.editable ? (
      <Space size={5}>
        <Button size="small" onClick={() => openEdit(r)}>编辑</Button>
        <Button size="small" onClick={() => test(r)}>测试</Button>
        <Popconfirm title="删除后不再参与路由，确定？" onConfirm={() => remove(r)}>
          <Button size="small" danger>删除</Button>
        </Popconfirm>
      </Space>
    ) : <Text type="secondary" style={{ fontSize: 12 }}>只读</Text> },
  ]

  const usage = cfg?.usage || { total: 0, by_tier: {}, top: [] }
  const usageCols = [
    { title: '身份', dataIndex: 'label', width: 190,
      render: (v, r) => v || (r.owner?.startsWith('ip:') ? 'IP 访客' : '—') },
    { title: '等级', dataIndex: 'tier', width: 100,
      render: (t) => <Tag color={TIER_COLOR[t]}>{TIER_LABEL[t] || t}</Tag> },
    { title: '今日提问', dataIndex: 'asks', align: 'right', width: 100,
      render: (v) => num(v) },
  ]

  return (
    <>
      {err ? <Alert type="error" showIcon message={err} style={{ marginBottom: 10 }} /> : null}
      {!pool.pool_enabled ? (
        <Alert type="warning" showIcon style={{ marginBottom: 10 }}
               message="API 池已关闭（KAUYAN_API_POOL=0），当前只用环境变量主/备通道" />
      ) : null}
      {!pool.secret_ok || !pool.crypto_ok ? (
        <Alert type="warning" showIcon style={{ marginBottom: 10 }}
               message={!pool.crypto_ok
                 ? '未安装 cryptography：不能新增/修改池通道 Key（环境通道不受影响）'
                 : '未配置 KAUYAN_SECRET：不能加密池通道 Key'} />
      ) : null}

      <Card title="全局频率限制" className="ka-card">
        <div className="ka-toolbar" style={{ flexWrap: 'wrap' }}>
          <Space size={10}>
            <Text>分级限流</Text>
            <Switch checked={enabled} onChange={setEnabled}
                    checkedChildren="开" unCheckedChildren="关" />
          </Space>
          <Space size={8}>
            <Text type="secondary">全局每分钟</Text>
            <InputNumber min={0} max={100000} value={gMin}
                         onChange={(v) => setGMin(v ?? 0)} style={{ width: 110 }} />
          </Space>
          <Space size={8}>
            <Text type="secondary">全局每日</Text>
            <InputNumber min={0} max={100000} value={gDay}
                         onChange={(v) => setGDay(v ?? 0)} style={{ width: 120 }} />
          </Space>
          <Button type="primary" onClick={saveGlobal}>保存全局</Button>
          <Text type="secondary" style={{ fontSize: 12 }}>
            0 = 不限；全局桶对所有登录/游客设备生效，IP 兜底仍走原限流
          </Text>
        </div>
      </Card>

      <Card title="游客全局预算 / IP 软阈值" className="ka-card">
        <div className="ka-toolbar" style={{ flexWrap: 'wrap' }}>
          <Space size={8}>
            <Text type="secondary">游客每日问答</Text>
            <InputNumber min={0} max={100000} value={ggAsk}
                         onChange={(v) => setGgAsk(v ?? 0)} style={{ width: 120 }} />
          </Space>
          <Space size={8}>
            <Text type="secondary">游客每日 token</Text>
            <InputNumber min={0} max={100000000} step={100000} value={ggTokens}
                         onChange={(v) => setGgTokens(v ?? 0)} style={{ width: 140 }} />
          </Space>
          <Space size={8}>
            <Text type="secondary">IP 软阈值</Text>
            <InputNumber min={0} max={100000} value={ipSoft}
                         onChange={(v) => setIpSoft(v ?? 0)} style={{ width: 110 }} />
          </Space>
          <Button type="primary" onClick={saveGuest}>保存游客预算</Button>
          <Text type="secondary" style={{ fontSize: 12 }}>
            游客全局上限与 IP 软阈值（达到后要求重新人机验证）；0 = 不限
          </Text>
        </div>
      </Card>

      <Card title="等级限额" className="ka-card">
        <Table rowKey="tier" size="small" columns={tierCols} dataSource={tiers}
               pagination={false} loading={loading} />
        <Text type="secondary" style={{ fontSize: 12 }}>
          限额优先级：单用户覆盖 &gt; 等级默认；管理员默认不限，但仍受全局桶约束。
        </Text>
      </Card>

      <Card title="今日用量" className="ka-card">
        <div className="ka-kpis" style={{ marginBottom: 4 }}>
          <Card className="ka-kpi">
            <Statistic title="今日提问" value={usage.total || 0} />
            <div className="ka-sub">
              {['guest', 'user', 'vip', 'admin'].map((t) => (
                <span key={t} style={{ marginRight: 8 }}>
                  {TIER_LABEL[t]} {num(usage.by_tier?.[t] || 0)}
                </span>
              ))}
            </div>
          </Card>
        </div>
        <Table rowKey="owner" size="small" columns={usageCols}
               dataSource={usage.top || []} pagination={false}
               locale={{ emptyText: '今日还没有提问' }} />
      </Card>

      <Card title="API 池（上游模型通道）" className="ka-card"
            extra={<Button type="primary" onClick={openNew}
                           disabled={!pool.secret_ok || !pool.crypto_ok}>新增通道</Button>}>
        <Table rowKey={(r) => r.id ?? `env-${r.name}`} size="small" columns={poolCols}
               dataSource={pool.items || []} pagination={false}
               loading={loading} scroll={{ x: 980 }} />
        <Text type="secondary" style={{ fontSize: 12 }}>
          Key 加密落库，列表只显示末 4 位；池通道失败冷却 30 秒并自动切下一通道，
          环境主/备始终兜底。优先级数字越小越先，权重影响同优先级轮询比例。
        </Text>
      </Card>

      <Modal open={!!editing} onCancel={() => setEditing(null)}
             onOk={saveChannel} okText={editing?.id ? '保存' : '添加'}
             title={editing?.id ? '编辑通道' : '新增通道'}>
        <div className="ka-form">
          <label>通道名</label>
          <Input value={editing?.name || ''} maxLength={40}
                 onChange={(e) => setEditing({ ...editing, name: e.target.value })}
                 placeholder="如：主通道 / 备用-1" />
          <label>Base URL（OpenAI 兼容）</label>
          <Input value={editing?.base_url || ''} maxLength={500}
                 onChange={(e) => setEditing({ ...editing, base_url: e.target.value })}
                 placeholder="https://.../v1" />
          <label>模型名</label>
          <Input value={editing?.model || ''} maxLength={100}
                 onChange={(e) => setEditing({ ...editing, model: e.target.value })}
                 placeholder="deepseek-v4.1-flash" />
          <label>API Key {editing?.id ? '（留空不修改）' : ''}</label>
          <Input.Password value={editing?.api_key || ''} maxLength={500}
                          onChange={(e) => setEditing({ ...editing, api_key: e.target.value })}
                          placeholder={editing?.id ? '留空保持原 Key' : 'sk-...'} />
          <label>优先级 / 权重</label>
          <Space>
            <InputNumber min={1} max={10000} value={editing?.priority}
                         onChange={(v) => setEditing({ ...editing, priority: v ?? 100 })}
                         style={{ width: 120 }} />
            <InputNumber min={1} max={20} value={editing?.weight}
                         onChange={(v) => setEditing({ ...editing, weight: v ?? 1 })}
                         style={{ width: 100 }} />
          </Space>
          <label>备注</label>
          <Input value={editing?.note || ''} maxLength={200}
                 onChange={(e) => setEditing({ ...editing, note: e.target.value })} />
          <Space>
            <Switch checked={!!editing?.enabled}
                    onChange={(v) => setEditing({ ...editing, enabled: v ? 1 : 0 })} />
            <Text type="secondary">启用（停用后不参与路由）</Text>
          </Space>
        </div>
      </Modal>
    </>
  )
}
