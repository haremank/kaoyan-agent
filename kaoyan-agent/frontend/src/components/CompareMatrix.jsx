// R2-F.2 Upgraded CompareMatrix:
// - Latin-first tabular-nums, right alignment, units hoisted to headers, U+2212 visual minus
// - Three-state null markers (`—` 未公布 / `N/A` 不适用 / `待核` 缺失) + legend/tooltip
// - Stable business rowKey, memoized columns, sorters, AntD 5.21 built-in `virtual` (>50 rows)
// - Mobile (<640px) single stacked frozen column (<=136px) to avoid viewport starvation
// - Inline Diverging Delta Bullet + q10-q90 confidence whisker micro-SVG
// - Hard `禁保` lock on small-quota / newly-opened / forbid-safe programs
// - Explicit truncation banner + RFC 4180 formula-safe CSV export with data version stamp
import React, { useEffect, useMemo, useState } from 'react'
import { Alert, Button, Table, Tag, Tooltip, message } from 'antd'
import { Share2, Check, Download } from 'lucide-react'
import { ky } from '../lib/client'
import { buildCompareSharePayload } from '../lib/compareShare'
import { useIsMobile } from '../hooks/useIsMobile'
import { ForecastBandBadge } from './ForecastBandBadge'

const VISUAL_MINUS = '\u2212'

function fmtVisualSigned(v) {
  if (v == null || Number.isNaN(Number(v))) return null
  const n = Number(v)
  if (n > 0) return `+${n}`
  if (n < 0) return `${VISUAL_MINUS}${Math.abs(n)}`
  return '0'
}

// Three-state null renderer: UNPUBLISHED -> '—', NOT_APPLICABLE -> 'N/A', PENDING_VERIFY -> '待核'
function renderThreeStateNull(row, field) {
  const stateMap = row?.null_states || {}
  const explicit = stateMap[field]
  const raw = explicit || row?.[`${field}_status`]
  if (raw === 'NOT_APPLICABLE' || raw === 'not_applicable') {
    return (
      <Tooltip title="该项不适用（如科目口径不同或非统一考试）">
        <span className="ky-null-na">N/A</span>
      </Tooltip>
    )
  }
  if (raw === 'PENDING_VERIFY' || raw === 'pending_verify' || raw === 'missing') {
    return (
      <Tooltip title="采集缺失，待官方公告核验">
        <span className="ky-null-pending">待核</span>
      </Tooltip>
    )
  }
  return (
    <Tooltip title="官方尚未公布该项数据">
      <span className="ky-null-unpub">—</span>
    </Tooltip>
  )
}

function escapeCsvCell(val) {
  let s = String(val ?? '').replaceAll(VISUAL_MINUS, '-')
  // Formula injection guard for Excel/Sheets
  if (/^[=+\-@\t\r]/.test(s)) s = `'${s}`
  if (/[",\n\r]/.test(s)) return `"${s.replaceAll('"', '""')}"`
  return s
}

function DeltaBullet({ value, snap }) {
  const delta = Number(value)
  const hasVal = value != null && Number.isFinite(delta)
  const q10 = snap?.w_q10 != null ? Number(snap.w_q10) : null
  const q90 = snap?.w_q90 != null ? Number(snap.w_q90) : null
  if (!hasVal && (q10 == null || q90 == null)) return null
  const minV = -20
  const maxV = 80
  const toX = (n) => Math.max(2, Math.min(82, 2 + ((n - minV) / (maxV - minV)) * 80))
  const zeroX = toX(0)
  const valX = hasVal ? toX(delta) : zeroX
  return (
    <svg width="84" height="14" viewBox="0 0 84 14" aria-hidden="true" className="ky-delta-bullet">
      <line x1="2" y1="7" x2="82" y2="7" stroke="#cbd5e1" strokeWidth="1.5" />
      <line x1={zeroX} y1="2" x2={zeroX} y2="12" stroke="#64748b" strokeWidth="1" strokeDasharray="2 1" />
      {q10 != null && q90 != null && (
        <line
          x1={toX(q10)} y1="7" x2={toX(q90)} y2="7"
          stroke="#0072B2" strokeOpacity="0.45" strokeWidth="5" strokeLinecap="round"
        />
      )}
      {hasVal && (
        <rect
          x={Math.min(zeroX, valX)}
          y="4.5"
          width={Math.max(2, Math.abs(valX - zeroX))}
          height="5"
          rx="1.5"
          fill={delta >= 0 ? '#D55E00' : '#009E73'}
        />
      )}
    </svg>
  )
}

function isForbidSafe(row, snap) {
  const smallQuota = row?.quota != null && Number(row.quota) <= 5
  const isNew = Boolean(row?.is_new || row?.new_program)
  const flag = Boolean(snap?.mcda_forbid_safe)
  return flag || smallQuota || isNew
}

export default function CompareMatrix({
  compareData,
  shareEnabled = false,
  onAskCompare,
  forecastsByKey = {},
}) {
  const [sharing, setSharing] = useState(false)
  const [shareUrl, setShareUrl] = useState('')
  const isMobile = useIsMobile()

  // Reset share URL whenever compareData changes so stale links never linger.
  useEffect(() => {
    setShareUrl('')
  }, [compareData])

  const columns = useMemo(() => {
    const scoreCol = {
      title: '院线(分)',
      dataIndex: 'yuanxian',
      width: 90,
      align: 'right',
      sorter: (a, b) => (Number(a.yuanxian) || -Infinity) - (Number(b.yuanxian) || -Infinity),
      onCell: () => ({ 'data-num': 'true', className: 'ky-num' }),
      onHeaderCell: () => ({ 'data-num': 'true' }),
      render: (v, r) => (v != null ? String(v) : renderThreeStateNull(r, 'yuanxian')),
    }
    const deltaCol = {
      title: '超国家线(分)',
      dataIndex: 'score_w',
      width: isMobile ? 116 : 158,
      align: 'right',
      sorter: (a, b) => (Number(a.score_w) || -Infinity) - (Number(b.score_w) || -Infinity),
      onCell: () => ({ 'data-num': 'true', className: 'ky-num' }),
      onHeaderCell: () => ({ 'data-num': 'true' }),
      render: (v, r) => {
        const snap = forecastsByKey[`${r.school}::${r.major_code}`]
        const txt = fmtVisualSigned(v)
        return (
          <div className="ky-delta-cell">
            <span>{txt ?? renderThreeStateNull(r, 'score_w')}</span>
            {!isMobile && <DeltaBullet value={v} snap={snap} />}
          </div>
        )
      },
    }
    const quotaCol = {
      title: '名额(人)',
      dataIndex: 'quota',
      width: 82,
      align: 'right',
      sorter: (a, b) => (Number(a.quota) || -Infinity) - (Number(b.quota) || -Infinity),
      onCell: () => ({ 'data-num': 'true', className: 'ky-num' }),
      onHeaderCell: () => ({ 'data-num': 'true' }),
      render: (v, r) => (v != null ? String(v) : renderThreeStateNull(r, 'quota')),
    }
    const yearCol = {
      title: '年份',
      dataIndex: 'year',
      width: 66,
      align: 'right',
      sorter: (a, b) => (Number(a.year) || 0) - (Number(b.year) || 0),
      onCell: () => ({ 'data-num': 'true', className: 'ky-num' }),
      render: (v, r) => (v != null ? String(v) : renderThreeStateNull(r, 'year')),
    }
    const riskCol = {
      title: '2027 风险与护栏',
      key: 'fc',
      width: 210,
      render: (_, r) => {
        const snap = forecastsByKey[`${r.school}::${r.major_code}`]
        const locked = isForbidSafe(r, snap)
        return (
          <div className="ky-risk-stack">
            {locked && (
              <Tooltip title="小名额（≤5人）、新建专业或预测模型标记高风险，硬锁禁止作为保底院校">
                <Tag color="red" style={{ marginInlineEnd: 4 }}>禁保</Tag>
              </Tooltip>
            )}
            <ForecastBandBadge snap={snap} />
          </div>
        )
      },
    }

    if (isMobile) {
      // Mobile (<640px): single stacked column <=136px so data columns stay readable on 375px screens.
      return [
        {
          title: '院校 / 专业',
          key: 'school_major',
          width: 136,
          fixed: 'left',
          render: (_, r) => (
            <div className="ky-cmp-stacked">
              <div className="ky-cmp-school">{r.school}</div>
              <div className="ky-cmp-major">{`${r.major_code} ${r.major_name || ''}`.trim()}</div>
            </div>
          ),
        },
        yearCol,
        scoreCol,
        deltaCol,
        quotaCol,
        riskCol,
      ]
    }

    return [
      { title: '院校', dataIndex: 'school', width: 136, fixed: 'left' },
      {
        title: '专业',
        dataIndex: 'major_code',
        width: 168,
        fixed: 'left',
        render: (v, r) => `${v} ${r.major_name || ''}`.trim(),
      },
      yearCol,
      scoreCol,
      deltaCol,
      quotaCol,
      riskCol,
    ]
  }, [forecastsByKey, isMobile])

  if (!compareData) return null

  const groups = compareData.groups || []
  const diffNotes = compareData.diff_annotations || []
  const hasTruncGroup = groups.some((g) => (g.n_programs || 0) > (g.items || []).length || g.truncated)
  const dataVersion = compareData.data_version || compareData.db_version || 'local-snapshot'

  const shareCompare = async () => {
    if (sharing) return
    const { items, citations } = buildCompareSharePayload(compareData, forecastsByKey)
    if (!items.length) return
    setSharing(true)
    try {
      const fd = new FormData()
      fd.append('payload', JSON.stringify({
        type: 'compare_v1',
        title: `院校专业对比（${items.length}项）`,
        notes: diffNotes.join('；'),
        items,
        citations,
        data_version: dataVersion,
      }))
      const r = await ky('/api/share', { method: 'POST', body: fd })
      const j = await r.json().catch(() => ({}))
      if (r.ok && j.url) {
        const full = `${location.origin}${j.url}`
        setShareUrl(full)
        try {
          await navigator.clipboard?.writeText(full)
          message.success('已生成并复制脱敏对比分享链接')
        } catch {
          message.info(`分享链接已生成：${full}`)
        }
      } else {
        message.error(j?.detail || '分享失败')
      }
    } catch {
      message.error('分享请求失败')
    } finally {
      setSharing(false)
    }
  }

  const exportCsv = () => {
    try {
      const header = ['分组', '院校', '专业代码', '专业名称', '年份', '院线(分)', '超国家线(分)', '名额(人)', '禁保锁定', '数据版本']
      const lines = [header.map(escapeCsvCell).join(',')]
      for (const g of groups) {
        for (const r of (g.items || [])) {
          const snap = forecastsByKey[`${r.school}::${r.major_code}`]
          const row = [
            g.label,
            r.school,
            r.major_code,
            r.major_name || '',
            r.year ?? '',
            r.yuanxian ?? '',
            r.score_w ?? '',
            r.quota ?? '',
            isForbidSafe(r, snap) ? '禁保' : '',
            dataVersion,
          ]
          lines.push(row.map(escapeCsvCell).join(','))
        }
      }
      lines.push('')
      lines.push(escapeCsvCell('# 图例：— = 官方未公布 | N/A = 不适用 | 待核 = 采集缺失；单位已上提表头'))
      lines.push(escapeCsvCell(`# 数据版本：${dataVersion} | 导出时间：${new Date().toISOString()}`))
      const blob = new Blob([`\uFEFF${lines.join('\r\n')}`], { type: 'text/csv;charset=utf-8;' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `kaoyan_compare_${String(dataVersion).replace(/[^A-Za-z0-9_-]/g, '_')}.csv`
      a.click()
      URL.revokeObjectURL(url)
      message.success('已导出决策对比单 CSV（含版本戳与三态空值图例）')
    } catch {
      message.error('CSV 导出失败，请重试')
    }
  }

  return (
    <div className="ky-compare-body" data-testid="compare-matrix">
      {diffNotes.length > 0 && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="跨专业 / 跨科目 / 分区差异标注"
          description={
            <ul style={{ margin: '4px 0 0 16px', padding: 0 }}>
              {diffNotes.map((d, i) => <li key={i}>{d}</li>)}
            </ul>
          }
        />
      )}
      {hasTruncGroup && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="已存在截断披露：部分分组展示行数少于总条目数，导出 CSV 可核对当前已载入明细。"
        />
      )}
      {groups.map((g) => {
        const items = g.items || []
        const useVirtual = items.length > 50
        return (
          <div key={g.key} className="ky-compare-group">
            <div className="ky-compare-group-head">
              <strong>{g.label}</strong>
              <Tag color={g.comparable ? 'green' : 'default'}>
                {g.comparable ? `${g.n_programs} 个可比专业` : `${g.n_programs} 项单列参考`}
              </Tag>
              {items.length < (g.n_programs || 0) && (
                <Tag color="orange">{`当前展示 ${items.length} / ${g.n_programs}`}</Tag>
              )}
            </div>
            <Table
              size="small"
              pagination={false}
              virtual={useVirtual}
              scroll={useVirtual ? { x: 'max-content', y: 460 } : { x: 'max-content' }}
              rowKey={(r) => `${g.key}::${r.school}::${r.major_code}::${r.year ?? ''}`}
              dataSource={items}
              columns={columns}
            />
          </div>
        )
      })}
      <div className="ky-cmp-legend">
        <span>空值图例：<strong>—</strong> 官方未公布 · <strong>N/A</strong> 不适用 · <strong>待核</strong> 采集缺失</span>
        <span>数据版本：<code>{dataVersion}</code> · 蓝条：q10–q90 区间</span>
      </div>
      <div style={{ marginTop: 12, display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          <Button icon={<Download size={14} />} onClick={exportCsv} data-testid="compare-csv-btn">
            导出决策单 CSV
          </Button>
          {shareEnabled && (
            <Button
              icon={shareUrl ? <Check size={14} /> : <Share2 size={14} />}
              loading={sharing}
              onClick={shareCompare}
              data-testid="compare-share-btn"
            >
              {shareUrl ? '已复制对比分享链接' : '生成脱敏对比分享链接'}
            </Button>
          )}
          {shareUrl && <span style={{ fontSize: 12, color: 'var(--ky-text-muted)' }}>{shareUrl}</span>}
        </div>
        {onAskCompare && (
          <Button type="primary" onClick={onAskCompare}>
            带着当前分组转入 AI 深度对比分析 →
          </Button>
        )}
      </div>
    </div>
  )
}
