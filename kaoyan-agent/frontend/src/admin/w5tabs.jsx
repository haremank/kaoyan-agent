// W5-B 管理台三 tab（PLAN-W5-REMAINING-20261130-01 阶段 B）：
// 数据中台（只读）/ 爬取监控（只读 + 门控草稿）/ 运维增强卡（B3）。
// 数据全部来自同端口 /api/admin/{data,crawl,opsx}/*；除门控草稿 POST 外全只读。
import React, { useCallback, useEffect, useMemo, useState } from 'react'
import { Alert, Button, Card, Col, Empty, Input, Modal, Progress, Row, Select,
         Space, Statistic, Table, Tag, Typography, message } from 'antd'
import EChartsBox from '../components/EChartsBox'
import * as echarts from 'echarts/core'
import { HeatmapChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, VisualMapComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { buildCoverageHeatmapOption } from '../charts/optionBuilders'
import { api, errText, fmtTime, num, pct } from '../adminUtil'
import '../admin-w5.css'

echarts.use([HeatmapChart, GridComponent, TooltipComponent, VisualMapComponent, CanvasRenderer])

const { Text } = Typography

function ModeTag({ mode }) {
  return mode === 'local'
    ? <Tag color="blue" data-testid="data-mode">本地数据仓台账</Tag>
    : <Tag color="gold" data-testid="data-mode">仅 catalog 元数据（生产降级）</Tag>
}

function KV({ k, v }) {
  return (
    <div className="ky5-kv">
      <span className="ky5-kv-k">{k}</span>
      <span className="ky5-kv-v">{v}</span>
    </div>
  )
}

// ---------- B1 数据中台（只读） ----------

export function DataTab({ refreshKey }) {
  const [d, setD] = useState(null)
  const [hub, setHub] = useState(null)
  const [gaps, setGaps] = useState(null)
  const [qual, setQual] = useState(null)
  const [fc, setFc] = useState(null)
  const [covMatrix, setCovMatrix] = useState(null)
  const [addedGapIds, setAddedGapIds] = useState({})
  const [sqlText, setSqlText] = useState('SELECT province, COUNT(*) AS schools FROM dim_school GROUP BY province ORDER BY schools DESC LIMIT 10')
  const [sqlBusy, setSqlBusy] = useState(false)
  const [sqlRes, setSqlRes] = useState(null)
  const [sqlErr, setSqlErr] = useState('')
  const [err, setErr] = useState('')

  const runSql = useCallback(async (overrideSql) => {
    const q = (typeof overrideSql === 'string' ? overrideSql : sqlText).trim()
    if (!q) return
    setSqlBusy(true); setSqlErr('')
    try {
      const fd = new URLSearchParams({ sql: q, max_rows: '200' })
      const res = await api('/api/admin/datahub/sql', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: fd.toString(),
      })
      setSqlRes(res)
    } catch (e) {
      setSqlErr(errText(e))
      setSqlRes(null)
    } finally {
      setSqlBusy(false)
    }
  }, [sqlText])

  const exportSqlCsv = useCallback(() => {
    if (!sqlRes?.columns?.length) return
    const esc = (v) => {
      let s = v == null ? '' : String(v)
      if (/^[=+\-@\t\r]/.test(s)) s = `'${s}`
      return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
    }
    const lines = [sqlRes.columns.map(esc).join(',')]
    for (const r of (sqlRes.rows || [])) lines.push(r.map(esc).join(','))
    const blob = new Blob(['\uFEFF' + lines.join('\n')], { type: 'text/csv;charset=utf-8' })
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = 'kaoyan-datahub-query.csv'
    a.click()
    URL.revokeObjectURL(a.href)
  }, [sqlRes])

  const load = useCallback(async () => {
    try {
      const [dataRes, hubRes, gapRes, qualRes, fcRes, covRes] = await Promise.all([
        api('/api/admin/data/overview'),
        api('/api/admin/datahub/overview').catch(() => null),
        api('/api/admin/datahub/gaps?limit=15').catch(() => null),
        api('/api/admin/quality/overview').catch(() => null),
        api('/api/admin/forecast/overview').catch(() => null),
        api('/api/admin/datahub/coverage-matrix').catch(() => null),
      ])
      setD(dataRes)
      setHub(hubRes)
      setGaps(gapRes)
      setQual(qualRes)
      setFc(fcRes)
      setCovMatrix(covRes)
      setErr('')
    } catch (e) { setErr(errText(e)) }
  }, [])
  useEffect(() => { load() }, [load, refreshKey]) // eslint-disable-line

  const heatmapOpt = useMemo(
    () => buildCoverageHeatmapOption(covMatrix, { dark: false }),
    [covMatrix],
  )

  if (err) return <Alert type="error" showIcon message={err} />
  if (!d) return <Card loading />

  const relCols = [
    { title: 'Release', dataIndex: 'name', ellipsis: true },
    { title: '定稿', dataIndex: 'finalized_at', width: 150, render: fmtTime },
    { title: '产物', dataIndex: 'files', width: 70, align: 'right',
      render: (f) => num(f?.length || 0) },
    { title: '体积', dataIndex: 'total_mb', width: 90, align: 'right',
      render: (v) => `${num(v)} MB` },
  ]
  const valCols = [
    { title: '检查', dataIndex: 'check_name', width: 200 },
    { title: '状态', dataIndex: 'status', width: 80,
      render: (s) => <Tag color={s === 'PASS' ? 'green' : s === 'FAIL' ? 'red'
        : 'default'}>{s}</Tag> },
    { title: '明细', dataIndex: 'detail', ellipsis: true },
    { title: '运行于', dataIndex: 'run_at', width: 150, render: fmtTime },
  ]
  const evalCols = [
    { title: '批次', dataIndex: 'stamp', width: 140 },
    { title: '案例', dataIndex: 'n', width: 70, render: num },
    { title: 'all_pass', dataIndex: 'all_pass', width: 90, render: pct },
    { title: '忠实度', dataIndex: 'faithfulness', width: 90, render: pct },
    { title: '引用精度', dataIndex: 'citation_precision', width: 90, render: pct },
    { title: '答切题', dataIndex: 'answer_relevance', width: 90, render: pct },
    { title: '变体拦截', key: 'var', width: 110,
      render: (_, r) => (r.variants_caught != null
        ? `${r.variants_caught}/${r.variants_n ?? '?'}`
        : '—') },
  ]
  const partCols = [
    { title: '域', dataIndex: 'label', width: 180 },
    { title: '表', dataIndex: 'table', width: 200 },
    { title: '行数', dataIndex: 'rows', width: 120, align: 'right',
      render: (v, r) => (v == null
        ? <Text type="secondary" style={{ fontSize: 12 }}>{r.error}</Text>
        : num(v)) },
  ]
  const qualIssueCols = [
    { title: '严重度', dataIndex: 'severity', width: 80,
      render: (s) => <Tag color={s === 'high' ? 'red' : s === 'medium' ? 'orange' : 'default'}>{s}</Tag> },
    { title: '类型', dataIndex: 'issue_type', width: 170 },
    { title: '学校', dataIndex: 'university_name', width: 150, ellipsis: true },
    { title: '年/码', key: 'ym', width: 110,
      render: (_, r) => `${r.year || '—'} / ${r.major_code || '—'}` },
    { title: '明细', dataIndex: 'detail', ellipsis: true },
  ]
  const btCols = [
    { title: '窗口', dataIndex: 'window_id', width: 100 },
    { title: '模型', dataIndex: 'model_version', width: 180, ellipsis: true },
    { title: 'n_eval', dataIndex: 'n_eval', width: 80, render: num },
    { title: 'MAE', dataIndex: 'mae', width: 80, render: (v) => (v == null ? '—' : Number(v).toFixed(2)) },
    { title: 'Hit@10', dataIndex: 'hit10', width: 80, render: pct },
    { title: 'Cov80', dataIndex: 'cov80', width: 80, render: pct },
    { title: 'Width80', dataIndex: 'width80', width: 90, render: (v) => (v == null ? '—' : Number(v).toFixed(1)) },
  ]

  const gapMonitorAdd = async (r) => {
    if (!r?.official_site) return
    try {
      await api('/api/admin/monitor/targets', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({ school: r.name || '', url: r.official_site }).toString(),
      })
      setAddedGapIds((prev) => ({ ...prev, [r.university_id]: true }))
      message.success(`已将 ${r.name} 加入监控池`)
    } catch (e) { message.error(errText(e)) }
  }

  const gapCols = [
    { title: '院校', dataIndex: 'name', width: 160, ellipsis: true },
    { title: '省份', dataIndex: 'province', width: 75 },
    { title: '近7天热度', dataIndex: 'recent_7d_hits', width: 95,
      render: (h) => (h > 0 ? <Tag color="volcano">{h} 次提问</Tag> : <Tag>0</Tag>) },
    { title: '层次', key: 'tier', width: 120,
      render: (_, r) => (
        <Space size={4}>
          {r.is_985 ? <Tag color="red">985</Tag> : null}
          {r.is_211 ? <Tag color="blue">211</Tag> : null}
          {r.is_dycl ? <Tag color="cyan">双一流</Tag> : null}
          {!r.is_985 && !r.is_211 && !r.is_dycl ? <Tag>普通</Tag> : null}
        </Space>
      ) },
    { title: '官网', dataIndex: 'official_site', ellipsis: true,
      render: (u) => (u ? <Text code>{u}</Text> : <Text type="secondary">缺官网</Text>) },
    { title: '操作', key: 'act', width: 100,
      render: (_, r) => (r.official_site ? (
        <Button size="small" disabled={!!addedGapIds[r.university_id]} onClick={() => gapMonitorAdd(r)}>
          {addedGapIds[r.university_id] ? '已加监控' : '+ 加入监控'}
        </Button>
      ) : <Text type="secondary" style={{ fontSize: 12 }}>待补URL</Text>) },
  ]

  return (
    <div data-testid="data-tab-root">
      {d.degraded ? <Alert type="info" showIcon message={d.degraded}
        style={{ marginBottom: 12 }} /> : null}
      {hub?.available ? (
        <Card
          size="small"
          className="ka-card"
          style={{ marginBottom: 12 }}
          data-testid="datahub-duckdb"
          title={
            <Space wrap>
              <span>DataHub 跨库实时总览</span>
              <Tag color="blue">
                SQLite 只读聚合
              </Tag>
              <Tag color={hub.rag_sidecar?.healthy ? 'green' : 'orange'}>
                RAG Sidecar {hub.rag_sidecar?.healthy ? '在线' : '离线/未配'}
              </Tag>
            </Space>
          }
        >
          <Row gutter={[12, 12]}>
            <Col xs={12} sm={6}>
              <Statistic title="院校主表" value={hub.catalog?.dim_school ?? 0} suffix="所" />
            </Col>
            <Col xs={12} sm={6}>
              <Statistic title="分数线主表" value={hub.catalog?.fact_score_line ?? 0} />
            </Col>
            <Col xs={12} sm={6}>
              <Statistic title="预测快照" value={hub.forecast?.snapshots ?? 0} />
            </Col>
            <Col xs={12} sm={6}>
              <Statistic
                title="FTS 文档校覆盖率"
                value={hub.fts?.coverage_pct ?? 0}
                suffix={`% (${hub.fts?.covered_schools ?? 0}/${hub.fts?.total_schools ?? 0})`}
              />
            </Col>
          </Row>
          <div style={{ marginTop: 10, padding: '8px 10px', background: '#f8fafc', borderRadius: 6, border: '1px solid #e2e8f0' }} data-testid="asset-lineage-bar">
            <Text type="secondary" style={{ fontSize: 12, marginRight: 8 }}>资产血缘链路：</Text>
            <Space wrap size={6}>
              <Tag color="blue">crawl.db 监控池</Tag>
              <Text type="secondary">→</Text>
              <Tag color="cyan">system.db ({num(hub.catalog?.fact_score_line ?? 0)} 行)</Tag>
              <Text type="secondary">→</Text>
              <Tag color={fc?.identity?.match ? 'green' : 'orange'}>
                forecast.db ({fc?.identity?.match ? 'SHA已绑定' : '待核验'})
              </Tag>
              <Text type="secondary">+</Text>
              <Tag color={hub.rag_sidecar?.healthy ? 'green' : 'orange'}>
                official_docs ({hub.fts?.coverage_pct ?? 0}%)
              </Tag>
              {hub.cache_telemetry?.llm ? (
                <Tag color="purple">
                  KV Cache {pct(hub.cache_telemetry.llm.cache_hit_ratio || 0)}
                </Tag>
              ) : null}
              {hub.cache_telemetry?.rag ? (
                <Tag color="geekblue">
                  RAG Cache {pct(hub.cache_telemetry.rag.hit_ratio || 0)} ({num(hub.cache_telemetry.rag.size || 0)})
                </Tag>
              ) : null}
            </Space>
          </div>
          {heatmapOpt ? (
            <div style={{ marginTop: 12 }} data-testid="datahub-coverage-heatmap">
              <Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 4 }}>
                院校层次 × 数据域覆盖热力图（实时只读聚合）
              </Text>
              <EChartsBox
                echarts={echarts}
                option={heatmapOpt}
                notMerge
                style={{ height: 215, width: '100%' }}
              />
            </div>
          ) : null}
          {gaps?.items?.length ? (
            <div style={{ marginTop: 10 }}>
              <Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 6 }}>
                待补齐官网公告学校缺口（共 {num(gaps.total)} 所，优先展示 985/211/双一流）
              </Text>
              <Table
                rowKey="university_id"
                size="small"
                columns={gapCols}
                dataSource={gaps.items}
                pagination={false}
              />
            </div>
          ) : null}
        </Card>
      ) : null}
      <Card size="small" className="ka-card" title={
        <Space>
          <span>只读 SQL 工作台</span>
          <Tag color="blue">
            引擎：{hub?.engine || 'sqlite_ro'}
          </Tag>
        </Space>
      } style={{ marginBottom: 12 }} data-testid="datahub-sql-playground">
        <Space wrap size={6} style={{ marginBottom: 8 }}>
          <Button size="small" onClick={() => { const s = 'SELECT province, COUNT(*) AS schools FROM dim_school GROUP BY province ORDER BY schools DESC LIMIT 12'; setSqlText(s); runSql(s) }}>省份院校 Top 12</Button>
          <Button size="small" onClick={() => { const s = 'SELECT year, COUNT(*) AS rows FROM fact_score_line WHERE year IS NOT NULL GROUP BY year ORDER BY year DESC'; setSqlText(s); runSql(s) }}>历年院线行数</Button>
          <Button size="small" onClick={() => { const s = 'SELECT model_version, feature_version, COUNT(*) AS n FROM fc.forecast_snapshots GROUP BY model_version, feature_version'; setSqlText(s); runSql(s) }}>预测快照概览</Button>
          <Button size="small" onClick={() => { const s = 'SELECT COUNT(*) AS docs FROM fts.docs'; setSqlText(s); runSql(s) }}>公告库文档数</Button>
        </Space>
        <Input.TextArea
          rows={3}
          value={sqlText}
          onChange={(e) => setSqlText(e.target.value)}
          placeholder="仅支持单条 SELECT / WITH / EXPLAIN 只读查询（上限 200 行，2s 超时）"
          style={{ fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace', fontSize: 12 }}
        />
        <Space style={{ marginTop: 8 }}>
          <Button type="primary" size="small" loading={sqlBusy} onClick={() => runSql()}>执行只读查询</Button>
          <Button size="small" disabled={!sqlRes?.rows?.length} onClick={exportSqlCsv}>导出 CSV</Button>
          {sqlRes ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {sqlRes.row_count} 行{sqlRes.truncated ? '（已截断）' : ''} · {sqlRes.elapsed_ms}ms · 已挂载 {(sqlRes.attached || []).join(', ')}
            </Text>
          ) : null}
        </Space>
        {sqlErr ? <Alert type="error" showIcon style={{ marginTop: 8 }} message={sqlErr} /> : null}
        {sqlRes?.columns?.length ? (
          <Table
            size="small"
            style={{ marginTop: 8 }}
            scroll={{ x: 'max-content', y: 260 }}
            pagination={{ pageSize: 20, showSizeChanger: false }}
            rowKey={(_, idx) => String(idx)}
            columns={sqlRes.columns.map((c, idx) => ({ title: c, dataIndex: idx, key: c, ellipsis: true }))}
            dataSource={(sqlRes.rows || []).map((r) => r.reduce((acc, v, i) => ({ ...acc, [i]: v == null ? '' : String(v) }), {}))}
          />
        ) : null}
      </Card>
      <Card size="small" className="ka-card" title={
        <Space>数据资产台账 <ModeTag mode={d.mode} /></Space>}>
        <div className="ka-toolbar">
          <Text type="secondary" style={{ fontSize: 12 }}>
            数据仓 {d.data_dir} · catalog 库 {d.catalog_db} · 采集 {d.generated_at}
          </Text>
        </div>
        <div data-testid="data-releases">
          <Table rowKey="name" size="small" columns={relCols}
            dataSource={d.releases} pagination={false} locale={{
              emptyText: <Empty description="无 releases 台账（生产降级）" /> }} />
          {d.integrity?.length ? (
            <div className="ky5-integrity">
              {d.integrity.map((x) => (
                <div key={x.name} className="ky5-integrity-item">
                  <b>{x.name}</b>
                  {x.lines.map((ln, i) => (
                    <div key={i} className="ky5-integrity-line">{ln}</div>
                  ))}
                </div>
              ))}
            </div>
          ) : null}
        </div>
      </Card>

      <Card size="small" className="ka-card" title="validate_db 最近结果（构建期 meta_check）"
        style={{ marginTop: 12 }} data-testid="data-validate">
        {d.validate?.summary ? (
          <Space style={{ marginBottom: 8 }}>
            <Tag color="green">PASS {d.validate.summary.PASS || 0}</Tag>
            <Tag color={d.validate.summary.FAIL ? 'red' : 'default'}>
              FAIL {d.validate.summary.FAIL || 0}</Tag>
            <Tag>INFO {d.validate.summary.INFO || 0}</Tag>
            <Text type="secondary" style={{ fontSize: 12 }}>
              最后运行 {fmtTime(d.validate.last_run_at)}
            </Text>
          </Space>
        ) : null}
        <Table rowKey="check_id" size="small" columns={valCols}
          dataSource={d.validate?.items || []} pagination={false} locale={{
            emptyText: <Empty description={d.validate?.note || '无记录'} /> }} />
      </Card>

      <Card size="small" className="ka-card" title="check_freshness 六域新鲜度（月历 SLA）"
        style={{ marginTop: 12 }}>
        {d.freshness?.available ? (
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              as_of {d.freshness.as_of} · 超域 {d.freshness.stale_count} 个
            </Text>
            <div className="ky5-fresh">
              {d.freshness.domains.map((x) => (
                <div className="ky5-fresh-row" key={x.domain}
                     data-testid="data-fresh-domain">
                  <span className="ky5-fresh-label">{x.label}</span>
                  <span className="ky5-fresh-meta">
                    {x.error
                      ? <Text type="warning" style={{ fontSize: 12 }}>{x.error}</Text>
                      : <>latest {x.latest || '—'} · 距今 {x.age_days ?? '—'} 天 · SLA {x.sla_days} 天</>}
                  </span>
                  <Tag color={x.stale ? 'red' : 'green'}>{x.stale ? '超SLA' : 'ok'}</Tag>
                </div>
              ))}
            </div>
          </div>
        ) : <Empty description={d.freshness?.note || '不可用'} />}
      </Card>

      <Card size="small" className="ka-card" title="eval 走势（judge 双口径报告）"
        style={{ marginTop: 12 }} data-testid="data-eval">
        <Table rowKey="stamp" size="small" columns={evalCols}
          dataSource={d.eval?.items || []} pagination={false} locale={{
            emptyText: <Empty description={d.eval?.note || '无报告'} /> }} />
        <Text type="secondary" style={{ fontSize: 12 }}>
          口径：scripts/eval_runner.py 报告（all_pass/忠实度/引用精度/答切题）；
          生产态无 _staging 报告 → 空（不伪造）。
        </Text>
      </Card>

      <Card size="small" className="ka-card" title="分区行数（catalog fact/dim/panel）"
        style={{ marginTop: 12 }} data-testid="data-partitions">
        <Table rowKey="table" size="small" columns={partCols}
          dataSource={d.partitions?.items || []} pagination={false} />
      </Card>

      {d.mode === 'catalog_only' && d.catalog_meta?.meta_build ? (
        <Card size="small" className="ka-card" title="catalog 元数据（降级视图）"
          style={{ marginTop: 12 }}>
          {Object.entries(d.catalog_meta.meta_build).map(([k, v]) => (
            <KV key={k} k={k} v={v} />
          ))}
        </Card>
      ) : null}

      {qual?.available ? (
        <Card size="small" className="ka-card" title={
          <Space wrap>
            <span>数据质量与卫生审计</span>
            {qual.release_version ? <Tag color="blue">{qual.release_version}</Tag> : null}
            <Tag>台账问题 {num(qual.total_issues)}</Tag>
          </Space>
        } style={{ marginTop: 12 }} data-testid="data-quality">
          <Space wrap style={{ marginBottom: 8 }}>
            <Tag color={qual.coverage?.province_area_nulls ? 'red' : 'green'}>
              province_area NULL {qual.coverage?.province_area_nulls ?? '—'}
            </Tag>
            <Tag color={qual.coverage?.natline_dirty_status ? 'red' : 'green'}>
              国家线脏状态 {qual.coverage?.natline_dirty_status ?? '—'}
            </Tag>
            <Tag color={qual.coverage?.invalid_code_citable1 ? 'red' : 'green'}>
              无效码 citable=1 {qual.coverage?.invalid_code_citable1 ?? '—'}
            </Tag>
            <Tag color={qual.coverage?.plan2027_degree_nulls ? 'orange' : 'green'}>
              2027计划缺学位类型 {qual.coverage?.plan2027_degree_nulls ?? '—'}
            </Tag>
            <Tag>2027覆盖校 {num(qual.coverage?.schools_with_plan2027)} / {num(qual.coverage?.total_schools)}</Tag>
          </Space>
          <Space wrap style={{ marginBottom: 8 }}>
            {(qual.issues_summary || []).map((x) => (
              <Tag key={`${x.issue_type}-${x.severity}`} color={x.severity === 'high' ? 'red' : 'default'}>
                {x.issue_type} ({x.severity}): {num(x.count)}
              </Tag>
            ))}
          </Space>
          <Table rowKey="issue_id" size="small" columns={qualIssueCols}
            dataSource={qual.recent_issues || []} pagination={{ pageSize: 8, size: 'small' }} />
        </Card>
      ) : null}

      {fc?.available ? (
        <Card size="small" className="ka-card" title={
          <Space wrap>
            <span>预测快照与回测监控</span>
            <Tag color={fc.identity?.match ? 'green' : 'red'}>
              {fc.identity?.match ? 'SHA-256 同源已绑定' : 'SHA-256 未匹配'}
            </Tag>
            {fc.meta?.model_version ? <Tag color="geekblue">{fc.meta.model_version}</Tag> : null}
            <Tag>快照 {num(fc.total_snapshots)}</Tag>
          </Space>
        } style={{ marginTop: 12 }} data-testid="data-forecast">
          <Space wrap style={{ marginBottom: 8 }}>
            {Object.entries(fc.tier_counts || {}).map(([tier, cnt]) => (
              <Tag key={tier}>{tier}: {num(cnt)}</Tag>
            ))}
          </Space>
          <Table rowKey="run_id" size="small" columns={btCols}
            dataSource={fc.backtest_runs || []} pagination={false} />
        </Card>
      ) : null}
    </div>
  )
}

// ---------- B2 爬取监控（只读 + 门控草稿） ----------

const KIND_OPTIONS = [
  { value: 'gapfill', label: '缺口补抓' },
  { value: 'refresh', label: '域数据刷新' },
  { value: 'audit', label: '审计复核' },
]

export function CrawlTab({ refreshKey }) {
  const [d, setD] = useState(null)
  const [mon, setMon] = useState(null)
  const [err, setErr] = useState('')
  const [kind, setKind] = useState('gapfill')
  const [domain, setDomain] = useState('')
  const [school, setSchool] = useState('')
  const [majorCode, setMajorCode] = useState('')
  const [year, setYear] = useState('')
  const [note, setNote] = useState('')
  const [draft, setDraft] = useState(null)
  const [monSchool, setMonSchool] = useState('')
  const [monUrl, setMonUrl] = useState('')
  const [monBatch, setMonBatch] = useState('')
  const [fleetPlan, setFleetPlan] = useState(null)
  const [fleetTel, setFleetTel] = useState(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      const [crawlRes, monRes, telRes] = await Promise.all([
        api('/api/admin/crawl/overview'),
        api('/api/admin/monitor/overview').catch(() => null),
        api('/api/admin/monitor/fleet-telemetry').catch(() => null),
      ])
      setD(crawlRes)
      setMon(monRes)
      setFleetTel(telRes)
      setErr('')
    } catch (e) { setErr(errText(e)) }
  }, [])
  useEffect(() => { load() }, [load, refreshKey]) // eslint-disable-line

  const seedMonitor = async () => {
    setBusy(true)
    try {
      const res = await api('/api/admin/monitor/targets/seed', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'limit=2000',
      })
      message.success(`已全量初始化监控目标：新增 ${res.inserted ?? 0} 条（候选 ${res.candidates ?? 0}）`)
      await load()
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const probeRust = async () => {
    setBusy(true)
    try {
      const res = await api('/api/admin/monitor/probe-rust', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'limit=60',
      })
      if (!res.ok) message.warning(res.error || 'crawl-rs 未就绪')
      else message.success(`Rust 并发探测完成：${res.probed ?? 0} 校，变更 ${res.changed ?? 0} 条`)
      await load()
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const loadFleetPlan = async () => {
    setBusy(true)
    try {
      const res = await api('/api/admin/monitor/fleet-plan?limit=5000')
      setFleetPlan(res)
      message.success(`已生成 5-VPS 编排清单：共 ${res.total_tasks ?? 0} 任务`)
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const healMonitor = async () => {
    setBusy(true)
    try {
      const res = await api('/api/admin/monitor/heal', { method: 'POST' })
      message.success(
        `自愈完成：扫描 ${res.scanned ?? 0} · VPS转派 ${res.tagged_anti_bot ?? 0} · 替换URL ${res.replaced_url ?? 0} · 退避 ${res.backed_off ?? 0} · 归档 ${res.archived_dead ?? 0}`
      )
      await load()
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const applySeasonal = async () => {
    setBusy(true)
    try {
      const res = await api('/api/admin/monitor/apply-seasonal', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'dry_run=false',
      })
      message.success(`已按 ${res.month ?? ''} 月节奏更新 ${res.updated ?? 0} 条目标轮询间隔`)
      await load()
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const previewFleetDispatch = async () => {
    setBusy(true)
    try {
      const res = await api('/api/admin/monitor/dispatch-fleet', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'limit=2000&dry_run=true',
      })
      const regionTxt = Object.entries(res.by_region || {}).map(([k, v]) => `${k}:${v}`).join(' · ') || '无'
      Modal.confirm({
        title: '5-VPS 舰队派发预览',
        content: `模式：${res.mode || 'fleet'}；待派发目标：${res.submitted ?? 0} 条；区域分布：${regionTxt}。是否立即执行真实派发？`,
        okText: '立即真实派发',
        cancelText: '仅预览关闭',
        onOk: async () => {
          const live = await api('/api/admin/monitor/dispatch-fleet', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'limit=2000&dry_run=false',
          })
          message.success(`5-VPS 已派发 ${live.submitted ?? 0} 条任务（mode=${live.mode}）`)
          await load()
        },
      })
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const probeNow = async () => {
    setBusy(true)
    try {
      const res = await api('/api/admin/monitor/probe', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'limit=5',
      })
      message.success(`抽检完成：探测 ${res.probed ?? 0} 个，正文变更 ${res.changed ?? 0} 条`)
      await load()
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const addMonTarget = async () => {
    if (!monUrl.trim()) return
    setBusy(true)
    try {
      await api('/api/admin/monitor/targets', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({ school: monSchool.trim(), url: monUrl.trim() }).toString(),
      })
      setMonSchool('')
      setMonUrl('')
      message.success('监控目标已保存')
      await load()
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const batchAddMon = async () => {
    if (!monBatch.trim()) return
    setBusy(true)
    try {
      const res = await api('/api/admin/monitor/targets/batch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({ lines: monBatch.trim() }).toString(),
      })
      setMonBatch('')
      message.success(`批量导入完成：成功 ${res.added ?? 0} 条${res.errors?.length ? `，失败 ${res.errors.length} 条` : ''}`)
      await load()
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const delMonTarget = async (id) => {
    setBusy(true)
    try {
      await api(`/api/admin/monitor/targets/${id}`, { method: 'DELETE' })
      message.success('已删除目标')
      await load()
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const genDraft = async () => {
    setBusy(true)
    try {
      const body = new URLSearchParams({ kind, domain, school, major_code: majorCode,
        year, note }).toString()
      const res = await api('/api/admin/crawl/draft', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body,
      })
      setDraft(res)
      message.info('草稿已生成（未执行）——请人工确认后到数据仓执行')
    } catch (e) { message.error(errText(e)) } finally { setBusy(false) }
  }

  const cols = [
    { title: '批次', dataIndex: 'name', ellipsis: true },
    { title: '类型', dataIndex: 'kind', width: 90, render: (v) => <Tag>{v}</Tag> },
    { title: '更新', dataIndex: 'updated_at', width: 150, render: fmtTime },
    { title: '顶层条目', dataIndex: 'entries', width: 90, align: 'right', render: num },
    { title: '体积', dataIndex: 'top_mb', width: 100, align: 'right',
      render: (v) => `${num(v)} MB` },
  ]

  if (err) return <Alert type="error" showIcon message={err} />
  if (!d) return <Card loading />

  const monCols = [
    { title: '院校', dataIndex: 'school', width: 130, ellipsis: true, render: (v) => v || '-' },
    { title: 'URL', dataIndex: 'url', ellipsis: true, render: (u) => <Text code>{u}</Text> },
    { title: '状态', dataIndex: 'last_status', width: 75,
      render: (s, r) => s ? <Tag color={s === 304 || s === 200 ? 'green' : 'red'}>{s}</Tag>
        : (r.last_error ? <Tag color="red">ERR</Tag> : <Tag>待检</Tag>) },
    { title: '最近检查', dataIndex: 'last_checked_at', width: 145, render: fmtTime },
    { title: '变更', dataIndex: 'last_changed_at', width: 145, render: fmtTime },
    { title: '操作', key: 'act', width: 70,
      render: (_, r) => <Button size="small" danger onClick={() => delMonTarget(r.id)}>删</Button> },
  ]

  return (
    <div data-testid="crawl-tab-root">
      {d.note ? <Alert type="info" showIcon message={d.note}
        style={{ marginBottom: 12 }} /> : null}
      {mon ? (
        <Card
          size="small"
          className="ka-card"
          style={{ marginBottom: 12 }}
          data-testid="crawl-monitor-card"
          title={
            <Space wrap>
              <span>官网增量监控探针 (httpx 304 + Link-Set Diff)</span>
              <Tag color="blue">目标 {num(mon.stats?.targets_total)}</Tag>
              <Tag color="green">304 命中 {num(mon.stats?.status_304)}</Tag>
              <Tag color="purple">24h 变更 {num(mon.stats?.changes_24h)}</Tag>
              <Tag color={mon.stats?.errors ? 'red' : 'default'}>异常 {num(mon.stats?.errors)}</Tag>
              {mon.stats?.anti_bot_vps ? (
                <Tag color="orange">VPS转派 {num(mon.stats.anti_bot_vps)}</Tag>
              ) : null}
              <Tag color={(mon.workers || []).length ? 'processing' : 'default'}>
                本机采集进程 {(mon.workers || []).length}
              </Tag>
            </Space>
          }
          extra={
            <Space wrap>
              <Button size="small" loading={busy} onClick={seedMonitor}>全量播种官网 (2000)</Button>
              <Button size="small" loading={busy} onClick={probeNow}>HTTP 并发抽检</Button>
              <Button size="small" type="primary" loading={busy} onClick={probeRust}>Rust 并发抽检 (60)</Button>
              <Button size="small" loading={busy} onClick={healMonitor}>异常自愈</Button>
              <Button size="small" loading={busy} onClick={applySeasonal}>季节调频</Button>
              <Button size="small" loading={busy} onClick={previewFleetDispatch}>5-VPS 派发预览</Button>
              <Button size="small" loading={busy} onClick={loadFleetPlan}>5-VPS 编排清单</Button>
            </Space>
          }
        >
          {fleetTel?.nodes?.length ? (
            <div style={{ marginBottom: 8, padding: '6px 10px', background: 'var(--ky-surface-2, #f8fafc)', borderRadius: 6, border: '1px solid var(--ky-border, #e2e8f0)' }} data-testid="fleet-telemetry-bar">
              <Text type="secondary" style={{ fontSize: 12, marginRight: 8 }}>5-VPS 舰队节点（阈值 ≥{fleetTel.min_tasks_for_fleet}）：</Text>
              <Space wrap size={6}>
                {fleetTel.nodes.map((n) => {
                  const pinCnt = (fleetTel.pinned_by_region || {})[n.region] || 0
                  const failCnt = (fleetTel.failing_by_region || {})[n.region] || 0
                  return (
                    <Tag key={n.id} color={failCnt > 0 ? 'orange' : 'blue'}>
                      {n.id} ({n.region}) · 绑 {pinCnt}{failCnt > 0 ? ` · 错 ${failCnt}` : ''}{n.monthly_traffic_cap_gb ? ` · 限${n.monthly_traffic_cap_gb}G` : ''}
                    </Tag>
                  )
                })}
              </Space>
            </div>
          ) : null}
          <Space wrap style={{ marginBottom: 8 }}>
            <Input size="small" style={{ width: 150 }} placeholder="院校名称（可选）"
              value={monSchool} onChange={(e) => setMonSchool(e.target.value)} />
            <Input size="small" style={{ width: 320 }} placeholder="https://... 研招公告页 URL"
              value={monUrl} onChange={(e) => setMonUrl(e.target.value)} />
            <Button size="small" loading={busy} onClick={addMonTarget}>添加监控</Button>
          </Space>
          <div style={{ display: 'flex', gap: 8, marginBottom: 8, alignItems: 'flex-start' }}>
            <Input.TextArea
              rows={2}
              style={{ flex: 1, fontSize: 12 }}
              placeholder="批量导入监控（每行：院校|https://...研招公告URL，单次最多200条）"
              value={monBatch}
              onChange={(e) => setMonBatch(e.target.value)}
            />
            <Button size="small" loading={busy} onClick={batchAddMon}>批量导入</Button>
          </div>
          {fleetPlan && (
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 8 }}
              message={`5-VPS 编排就绪：总任务 ${fleetPlan.total_tasks} · crawl-rs=${fleetPlan.crawl_rs_ready ? '就绪' : '未编译'} · ctl=${fleetPlan.used_ctl_plan ? '已规划' : '仅导出'}`}
              description={`节点分布：${JSON.stringify(fleetPlan.by_region || {})} ｜ 预检命令：${fleetPlan.preflight_cmd}`}
            />
          )}
          <Table
            rowKey="id"
            size="small"
            columns={monCols}
            dataSource={mon.targets || []}
            pagination={{ pageSize: 8, size: 'small' }}
            locale={{ emptyText: <Empty description="暂无监控目标，点击右上角从 catalog 初始化" /> }}
          />
          {(mon.changes || []).length ? (
            <div style={{ marginTop: 10 }}>
              <Text strong style={{ fontSize: 12 }}>最近正文变更记录</Text>
              {(mon.changes || []).slice(0, 6).map((c) => (
                <div key={c.id} style={{ fontSize: 12, marginTop: 4 }}>
                  <Tag color={c.pushed_feed ? 'green' : 'default'}>
                    {c.pushed_feed ? '已推Feed' : '仅记录'}
                  </Tag>
                  <b>{c.school || c.url}</b> · {fmtTime(c.detected_at)} — {c.excerpt}
                </div>
              ))}
            </div>
          ) : null}
        </Card>
      ) : null}
      <Card size="small" className="ka-card" title={
        <Space>数据产线台账（只读） <ModeTag mode={d.mode} /></Space>}>
        <div className="ka-toolbar">
          <Text type="secondary" style={{ fontSize: 12 }}>
            {d.data_dir ? `数据仓 ${d.data_dir} · ` : ''}
            批次 {num((d.pipeline || []).length)} 个 · 类型分布 {Object.entries(d.summary || {}).map(([k, v]) => `${k}×${v}`).join(' / ') || '—'}
          </Text>
        </div>
        <div data-testid="crawl-ledger">
          <Table rowKey="name" size="small" columns={cols}
            dataSource={d.pipeline || []} pagination={false} locale={{
              emptyText: <Empty description="生产态：产线在本地数据仓，本机不跨机读取" /> }} />
        </div>
      </Card>

      <Card size="small" className="ka-card" title="补抓/刷新草稿（门控，默认关闭）"
        style={{ marginTop: 12 }}>
        {!d.draft_gate?.enabled ? (
          <Alert type="warning" showIcon data-testid="crawl-draft-gate"
            message={`草稿通道关闭（${d.draft_gate?.env} 默认 ${d.draft_gate?.default}）`}
            description="启用需在服务端显式设置该 env=1。即便启用，本台也只能生成草稿文本：人工确认后到 kaoyan-data 仓按其产线门禁执行，管理台不做跨机触发执行。" />
        ) : (
          <div data-testid="crawl-draft-form">
            <Space wrap style={{ marginBottom: 8 }}>
              <Select value={kind} onChange={setKind} options={KIND_OPTIONS}
                style={{ width: 140 }} />
              <Input value={domain} onChange={(e) => setDomain(e.target.value)}
                placeholder="域（如 retest/plan）" style={{ width: 150 }} />
              <Input value={school} onChange={(e) => setSchool(e.target.value)}
                placeholder="校名（可空）" style={{ width: 170 }} />
              <Input value={majorCode} onChange={(e) => setMajorCode(e.target.value)}
                placeholder="专业码（可空）" style={{ width: 130 }} />
              <Input value={year} onChange={(e) => setYear(e.target.value)}
                placeholder="年份（可空）" style={{ width: 100 }} />
              <Input value={note} onChange={(e) => setNote(e.target.value)}
                placeholder="备注（可空）" style={{ width: 170 }} />
              <Button type="primary" loading={busy} onClick={genDraft}>生成草稿</Button>
            </Space>
            <Text type="secondary" style={{ fontSize: 12, display: 'block' }}>
              草稿只在响应里返回，不落盘、不执行、不跨机；执行由人持确认到 kaoyan-data 仓完成。
            </Text>
          </div>
        )}
        {draft ? (
          <Card size="small" type="inner" title={
            <Space>草稿 {draft.draft_id}
              <Tag color="orange">未执行 · 待人工确认</Tag></Space>}
            style={{ marginTop: 10 }} data-testid="crawl-draft-result">
            <pre className="ky5-draft-pre">{JSON.stringify(draft, null, 2)}</pre>
          </Card>
        ) : null}
      </Card>
    </div>
  )
}

// ---------- B3 运维增强（并入「运营」tab） ----------

export function OpsInfra({ refreshKey }) {
  const [d, setD] = useState(null)
  const [err, setErr] = useState('')

  const load = useCallback(async () => {
    try { setD(await api('/api/admin/opsx/summary?days=14')); setErr('') }
    catch (e) { setErr(errText(e)) }
  }, [])
  useEffect(() => { load() }, [load, refreshKey]) // eslint-disable-line

  if (err) return <Alert type="error" showIcon message={err} style={{ marginTop: 12 }} />
  if (!d) return <Card loading style={{ marginTop: 12 }} />

  const lane = d.lane || {}
  const assets = d.assets || {}
  const backups = d.backups || {}
  const soak = d.soak || {}
  const bkCols = [
    { title: '产物', dataIndex: 'name', ellipsis: true },
    { title: '体积', dataIndex: 'mb', width: 90, align: 'right',
      render: (v) => `${num(v)} MB` },
    { title: '类型', dataIndex: 'kind', width: 80, render: (v) => <Tag>{v}</Tag> },
    { title: '时间', dataIndex: 'modified', width: 140, render: fmtTime },
  ]

  return (
    <div data-testid="opsx-root" style={{ marginTop: 12 }}>
      <Row gutter={12}>
        <Col xs={24} md={12}>
          <Card size="small" className="ka-card" title="fast/deep lane 占比（近 14 天）"
            data-testid="opsx-lane">
            {lane.available ? (
              <>
                <Row gutter={8}>
                  <Col span={8}><Statistic title="fast 轨" value={num(lane.fast)} /></Col>
                  <Col span={8}><Statistic title="deep 轨" value={num(lane.deep)} /></Col>
                  <Col span={8}><Statistic title="deep 占比"
                    value={lane.deep_ratio == null ? '—' : pct(lane.deep_ratio)} /></Col>
                </Row>
                <Progress percent={Math.round((lane.deep_ratio || 0) * 100)}
                  size="small" style={{ marginTop: 8 }} />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  口径：ask_metrics_daily lane_fast_count/lane_deep_count SUM（W5b 双轨）。
                </Text>
              </>
            ) : <Empty description={lane.note || '不可用'} />}
          </Card>
        </Col>
        <Col xs={24} md={12}>
          <Card size="small" className="ka-card" title="assets 存储水位"
            data-testid="opsx-assets">
            {assets.available ? (
              <>
                <Row gutter={8}>
                  <Col span={8}><Statistic title="库内资产" value={num(assets.rows)} /></Col>
                  <Col span={8}><Statistic title="落盘文件" value={num(assets.files)} /></Col>
                  <Col span={8}><Statistic title="占用" suffix="MB"
                    value={num(assets.mb)} /></Col>
                </Row>
                {assets.expired_rows != null && assets.expired_rows > 0 ? (
                  <Alert type="warning" showIcon style={{ marginTop: 8 }}
                    message={`过期未清资产 ${assets.expired_rows} 行（读端过期判定留账项）`} />
                ) : null}
                <Text type="secondary" style={{ fontSize: 12 }}>
                  根目录 {assets.root}（只读统计，不做清理动作）。
                </Text>
              </>
            ) : <Empty description="不可用" />}
          </Card>
        </Col>
      </Row>
      <Row gutter={12} style={{ marginTop: 12 }}>
        <Col xs={24} md={12}>
          <Card size="small" className="ka-card" title="备份产物清单（最近 20）"
            data-testid="opsx-backups">
            {backups.available ? (
              <Table rowKey="name" size="small" columns={bkCols}
                dataSource={backups.items || []} pagination={false} />
            ) : (
              <Empty description={backups.note || '备份目录不在本机（不跨机读取）'} />
            )}
          </Card>
        </Col>
        <Col xs={24} md={12}>
          <Card size="small" className="ka-card" title="soak 水位（本地摘要，只读）"
            data-testid="opsx-soak">
            {soak.available ? (
              <>
                <Row gutter={8}>
                  <Col span={6}><Statistic title="采样" value={num(soak.samples)} /></Col>
                  <Col span={6}><Statistic title="24h 采样"
                    value={num(soak.samples_24h)} /></Col>
                  <Col span={6}><Statistic title="RSS 峰值" suffix="MB"
                    value={soak.rss_max_mb == null ? '—' : num(soak.rss_max_mb)} /></Col>
                  <Col span={6}>
                    <div style={{ paddingTop: 6 }}>
                      {soak.leak == null
                        ? <Tag>未满 24h</Tag>
                        : <Tag color={soak.leak ? 'red' : 'green'}>
                            {soak.leak ? '疑似泄漏' : '无泄漏'}</Tag>}
                    </div>
                  </Col>
                </Row>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  首采 {fmtTime(soak.first_ts)} · 末采 {fmtTime(soak.last_ts)} ·
                  解析口径同 check_soak.py；本接口不 ssh 生产。
                </Text>
              </>
            ) : <Empty description={soak.note || 'soak 日志不在本机'} />}
          </Card>
        </Col>
      </Row>
    </div>
  )
}
