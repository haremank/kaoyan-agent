// R2-F.5：调剂风向与一志愿保护只读雷达（GET /api/adjust-radar；缺列诚实标未采集）
import React, { useEffect, useState } from 'react'
import { Alert, Drawer, Input, Table, Tag } from 'antd'
import { ky } from '../lib/client'

const PROTECT_META = {
  first_choice_strict: { color: 'blue', label: '一志愿严格保护' },
  transfer_friendly: { color: 'green', label: '接收较多调剂' },
  mixed: { color: 'gold', label: '一志愿+少量调剂' },
  unknown: { color: 'default', label: '一志愿/调剂未采集' },
}

export default function AdjustRadar({ open, onClose, school = '', majorCode = '' }) {
  const [kwSchool, setKwSchool] = useState(school)
  const [kwCode, setKwCode] = useState(majorCode)
  const [data, setData] = useState({ rows: [], available: false })
  const [busy, setBusy] = useState(false)

  useEffect(() => { setKwSchool(school || '') }, [school])
  useEffect(() => { setKwCode(majorCode || '') }, [majorCode])

  useEffect(() => {
    if (!open) return undefined
    let alive = true
    const timer = setTimeout(() => {
      setBusy(true)
      ky(`/api/adjust-radar?school=${encodeURIComponent(kwSchool)}&major_code=${encodeURIComponent(kwCode)}&limit=50`)
        .then(r => (r.ok ? r.json() : { rows: [], available: false }))
        .then(j => { if (alive) setData(j || { rows: [], available: false }) })
        .catch(() => { if (alive) setData({ rows: [], available: false }) })
        .finally(() => { if (alive) setBusy(false) })
    }, 220)
    return () => { alive = false; clearTimeout(timer) }
  }, [open, kwSchool, kwCode])

  return (
    <Drawer
      title="调剂风向与一志愿保护雷达"
      open={open}
      onClose={onClose}
      width="min(600px, 100vw)"
      data-testid="adjust-radar-drawer"
    >
      <div style={{ display: 'flex', gap: 8, marginBottom: 12 }}>
        <Input
          allowClear
          placeholder="筛选院校（可选）"
          value={kwSchool}
          onChange={e => setKwSchool(e.target.value)}
        />
        <Input
          allowClear
          placeholder="专业代码前缀，如 0854"
          value={kwCode}
          onChange={e => setKwCode(e.target.value)}
        />
      </div>

      {!data.available && !busy && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="当前快照缺一志愿/调剂明细列，暂标「未采集」不作猜测（待数据补全 P1-D4/R2-D4 到位后自动点亮）"
        />
      )}

      <Table
        size="small"
        loading={busy}
        rowKey={(r, i) => `${r.school}-${r.major_code}-${r.year}-${i}`}
        dataSource={data.rows || []}
        pagination={{ pageSize: 12 }}
        scroll={{ x: 'max-content' }}
        columns={[
          { title: '院校', dataIndex: 'school', width: 130 },
          { title: '专业码', dataIndex: 'major_code', width: 80 },
          { title: '年份', dataIndex: 'year', width: 60 },
          {
            title: '一志愿/调剂人数', key: 'cnt', width: 120,
            render: (_, r) => (
              r.n_first_choice != null || r.n_transfer != null
                ? `${r.n_first_choice ?? '—'} / ${r.n_transfer ?? '—'}`
                : '未采集'
            ),
          },
          {
            title: '状态标牌', dataIndex: 'protect_status', width: 135,
            render: (v) => {
              const meta = PROTECT_META[v] || PROTECT_META.unknown
              return <Tag color={meta.color}>{meta.label}</Tag>
            },
          },
        ]}
      />
    </Drawer>
  )
}
