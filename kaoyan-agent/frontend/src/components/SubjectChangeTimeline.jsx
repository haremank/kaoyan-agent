// R2-F.4：改考脉冲时间轴与报考资格预检条（GET /api/subject-changes + /api/eligibility）
import React, { useEffect, useState } from 'react'
import { Alert, Drawer, Segmented, Table, Tag } from 'antd'
import { ky, _safeUrl } from '../lib/client'

export default function SubjectChangeTimeline({
  open,
  onClose,
  school = '',
  majorCode = '',
}) {
  const [changes, setChanges] = useState([])
  const [lineage, setLineage] = useState([])
  const [elig, setElig] = useState({ rows: [], available: false })
  const [eqFilter, setEqFilter] = useState('all')
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (!open) return undefined
    let alive = true
    setBusy(true)
    const eqParam = eqFilter === 'eq' ? '&equivalent_ok=true' : (eqFilter === 'cross' ? '&cross_major_ok=true' : '')
    Promise.all([
      ky(`/api/subject-changes?school=${encodeURIComponent(school)}&major_code=${encodeURIComponent(majorCode)}&limit=40`)
        .then(r => (r.ok ? r.json() : { changes: [], lineage: [] })).catch(() => ({ changes: [], lineage: [] })),
      ky(`/api/eligibility?school=${encodeURIComponent(school)}&major_code=${encodeURIComponent(majorCode)}${eqParam}&limit=40`)
        .then(r => (r.ok ? r.json() : { rows: [], available: false })).catch(() => ({ rows: [], available: false })),
    ]).then(([sc, el]) => {
      if (!alive) return
      setChanges(sc.changes || [])
      setLineage(sc.lineage || [])
      setElig(el || { rows: [], available: false })
    }).finally(() => { if (alive) setBusy(false) })
    return () => { alive = false }
  }, [open, school, majorCode, eqFilter])

  return (
    <Drawer
      title={`改考时间轴与资格预检${school ? ` · ${school}` : ''}`}
      open={open}
      onClose={onClose}
      width="min(760px, 100vw)"
      data-testid="subject-change-drawer"
    >
      <div style={{ marginBottom: 12, display: 'flex', alignItems: 'center', gap: 8 }}>
        <span>资格筛选：</span>
        <Segmented
          size="small"
          value={eqFilter}
          onChange={setEqFilter}
          options={[
            { label: '全部', value: 'all' },
            { label: '收同等学力', value: 'eq' },
            { label: '允许跨考', value: 'cross' },
          ]}
        />
      </div>

      {!elig.available && !busy && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="结构化报考资格规则暂未入库，资格细节请核对院校当年招生简章"
        />
      )}

      {elig.available && elig.rows?.length > 0 && (
        <div style={{ marginBottom: 14 }}>
          <div style={{ fontWeight: 600, marginBottom: 6 }}>报考资格规则</div>
          <Table
            size="small"
            pagination={false}
            rowKey={(r, i) => r.rule_id || i}
            dataSource={elig.rows}
            scroll={{ x: 'max-content' }}
            columns={[
              { title: '院校', dataIndex: 'school', width: 120 },
              { title: '版本', dataIndex: 'year', width: 72 },
              { title: '专业码', dataIndex: 'major_code', width: 80, render: v => v === '*' ? '全校规则' : v },
              {
                title: '同等学力', dataIndex: 'allows_equivalent', width: 80,
                render: v => (v === 1 ? <Tag color="green">允许</Tag> : v === 0 ? <Tag color="red">不收</Tag> : '未列'),
              },
              {
                title: '跨考', dataIndex: 'allows_cross_major', width: 70,
                render: v => (v === 1 ? <Tag color="green">允许</Tag> : v === 0 ? <Tag color="red">受限</Tag> : '未列'),
              },
              { title: '条款', dataIndex: 'rule_summary', render: (summary, row) => {
                const url = _safeUrl(row.evidence_url)
                return <>{summary || '条款摘要未列'}{' '}{url
                  ? <a href={url} target="_blank" rel="noreferrer">查看招生简章</a>
                  : '原文链接缺失'}</>
              } },
            ]}
          />
        </div>
      )}

      {lineage.length > 0 && (
        <div style={{ marginBottom: 14 }}>
          <div style={{ fontWeight: 600, marginBottom: 6 }}>学院拆分 / 专业代码沿革</div>
          {lineage.map((ln, idx) => (
            <div key={ln.lineage_id || idx} style={{ fontSize: 12, marginBottom: 4 }}>
              <Tag color="purple">{ln.effective_year}年</Tag>
              <span>{ln.direction_note || `${ln.src_entity || ln.src_code} → ${ln.dst_entity || ln.dst_code}`}</span>
            </div>
          ))}
        </div>
      )}

      <div style={{ fontWeight: 600, marginBottom: 6 }}>初试科目变更</div>
      <Table
        size="small"
        loading={busy}
        rowKey={(r, i) => `${r.school}-${r.major_code}-${r.to_year}-${i}`}
        dataSource={changes}
        pagination={{ pageSize: 10 }}
        scroll={{ x: 'max-content' }}
        columns={[
          { title: '院校', dataIndex: 'school', width: 120 },
          { title: '专业', dataIndex: 'major_code', width: 110, render: (v, r) => `${v} ${r.major_name || ''}`.trim() },
          { title: '变更年份', dataIndex: 'to_year', width: 72, render: (v, r) => `${r.from_year || '?'}→${v}` },
          { title: '类型', dataIndex: 'change_type', width: 90, render: v => <Tag color="orange">{v}</Tag> },
          { title: '科目变化', key: 'sig', render: (_, r) => (
            <div>
              <div>{r.from_signature || '旧版资料缺失'} → {r.to_signature || '新版资料缺失'}</div>
              {r.announced_at && <div>公告日期 {r.announced_at}</div>}
              {r.is_retrospective === 1 && <Tag>事后比对</Tag>}
              <details>
                <summary>查看证据状态</summary>
                <div>{r.evidence || '库内未列对照记录'}</div>
                <div>旧版和新版的公告链接未分别收录</div>
              </details>
            </div>
          ) },
        ]}
      />
    </Drawer>
  )
}
