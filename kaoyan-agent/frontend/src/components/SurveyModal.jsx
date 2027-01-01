// 2027 考研 AI 助手 · 有奖问卷弹窗（站内即时提额 +30 次/日）
import React, { useCallback, useEffect, useState } from 'react'
import { Alert, Button, Checkbox, Input, Modal, Radio, Rate, Select, Space, Tag, message } from 'antd'
import { ky } from '../lib/client'
import { getGuestDeviceId } from '../lib/guestStore'

const SURVEY_LOCAL_KEY = 'ky_survey_2027_done'

const STAGES = ['2027 一战', '2027 二战', '2028 提前规划', '家长/老师/辅导参考']
const DISCIPLINES = [
  '工学 (含408计算机/电子信息)', '工学 (非408)', '经管 (199管理类联考)',
  '金融 / 应统 / 经济类', '临床医学 / 医药卫生', '法律硕士', '人文社科 / 教育 / 艺术', '其他',
]
const NEEDS = [
  '查目标校历年院线与复录比', '考分定位与冲稳保推荐', '看2027改考408与扩缩招变动',
  '找同初试科目平替备选院校', '订阅目标校官网公告实时监控',
]
const TRUST_OPTS = [
  '能给出明确的参考总分区间', '能解释为什么涨分或可能爆冷',
  '能一键查看同科目平替院校', '确认数据与官网最新招简同步',
]
const PAIN_OPTS = [
  '想查的冷门学校/专业库里没有', '学制、学费或复试占比缺项较多',
  '动态提醒重复或官网抓得不够全', 'AI 回答的依据来源不够直观', '页面交互还不够顺手',
]
const PAY_OPTS = [
  '基础问答永久免费，深度官网强提醒/调剂报告按考季付费',
  '邀请同学助力/完成任务免费解锁高级额度',
  '仅接受完全免费使用',
]

export default function SurveyModal({ open, onClose, authName, onOpenAuth, onStatusChange }) {
  const [status, setStatus] = useState(null)
  const [busy, setBusy] = useState(false)
  const [q1Stage, setQ1Stage] = useState('2027 一战')
  const [q1Disc, setQ1Disc] = useState('工学 (含408计算机/电子信息)')
  const [q2Needs, setQ2Needs] = useState(['查目标校历年院线与复录比', '考分定位与冲稳保推荐'])
  const [q3Chat, setQ3Chat] = useState(4)
  const [q3Query, setQ3Query] = useState(4)
  const [q3Forecast, setQ3Forecast] = useState(4)
  const [q3Feed, setQ3Feed] = useState(4)
  const [q4Trust, setQ4Trust] = useState(TRUST_OPTS[0])
  const [q5School, setQ5School] = useState('')
  const [q5Detail, setQ5Detail] = useState('')
  const [q6Pain, setQ6Pain] = useState(PAIN_OPTS[0])
  const [q7Pay, setQ7Pay] = useState(PAY_OPTS[0])
  const [q8Suggest, setQ8Suggest] = useState('')

  const loadStatus = useCallback(async () => {
    try {
      const r = await ky('/api/survey/status')
      if (r.ok) {
        const d = await r.json()
        setStatus(d)
        onStatusChange?.(d)
      }
    } catch { /* ignore */ }
  }, [onStatusChange])

  useEffect(() => {
    if (open) loadStatus()
  }, [open, loadStatus])

  const claimReward = async () => {
    setBusy(true)
    try {
      const r = await ky('/api/survey/claim', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ device_id: getGuestDeviceId() || '' }),
      })
      const d = await r.json().catch(() => ({}))
      if (r.ok) {
        message.success(`站内奖励已到账！当前每日提问额度：${d.ask_per_day} 次/日`)
        await loadStatus()
      } else {
        message.error(d.detail || '领取失败，请先完成问卷')
      }
    } catch {
      message.error('网络异常')
    } finally {
      setBusy(false)
    }
  }

  const submit = async () => {
    if (!q1Stage) {
      message.warning('请先选择当前备考阶段（Q1）')
      return
    }
    setBusy(true)
    try {
      const r = await ky('/api/survey/submit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          campaign_id: '2027_launch_v1',
          answers: {
            q1_stage: q1Stage,
            q1_discipline: q1Disc,
            q2_needs: q2Needs.slice(0, 3),
            q3_scores: { chat: q3Chat, query: q3Query, forecast: q3Forecast, feed: q3Feed },
            q4_trust: q4Trust,
            q5_school: q5School.trim(),
            q5_detail: q5Detail.trim(),
            q6_pain: q6Pain,
            q7_willingness: q7Pay,
            q8_suggestion: q8Suggest.trim(),
          },
        }),
      })
      const d = await r.json().catch(() => ({}))
      if (!r.ok) {
        message.error(d.detail || '提交失败，请重试')
        return
      }
      try { localStorage.setItem(SURVEY_LOCAL_KEY, '1') } catch { /* ignore */ }
      if (d.reward_granted) {
        message.success(`提交成功！每日提问额度已即时 +${d.reward_delta || 30} 次/日（当前 ${d.ask_per_day} 次/日）`)
      } else if (d.need_login_to_claim) {
        message.success('问卷已提交！登录或注册账号后即可一键领取 +30 次/日提额奖励。')
      }
      await loadStatus()
    } catch {
      message.error('网络异常')
    } finally {
      setBusy(false)
    }
  }

  const alreadyDone = Boolean(status?.completed)
  const granted = Boolean(status?.reward_granted)

  return (
    <Modal
      open={open}
      onCancel={onClose}
      footer={null}
      width={620}
      title={
        <Space wrap>
          <span>2027 考研 AI 助手 · 有奖用户体验问卷</span>
          <Tag color="gold">站内即时提额 +{status?.reward_offer_day || 30} 次/日</Tag>
        </Space>
      }
      data-testid="homepage-survey-modal"
    >
      {alreadyDone ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <Alert
            type={granted ? 'success' : 'info'}
            showIcon
            message={granted ? '你已完成本轮问卷，+30 次/日提问额度已发放到账' : '你已完成问卷，登录后可立即领取 +30 次/日提问额度'}
            description={
              granted
                ? `当前账号每日提问上限：${status?.ask_per_day ?? '—'} 次/日。如在「Q5 数据缺口线索」中填写了学校，我们已自动同步进入数据核查队列。`
                : '登录账号后点击下方「一键领取提额」即可自动叠加至你的账户。'
            }
          />
          {!granted && (
            <Space>
              {authName ? (
                <Button type="primary" loading={busy} onClick={claimReward}>一键领取 +30 次/日额度</Button>
              ) : (
                <Button type="primary" onClick={() => { onClose?.(); onOpenAuth?.('register') }}>
                  去登录 / 注册领额度
                </Button>
              )}
              <Button onClick={onClose}>关闭</Button>
            </Space>
          )}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14, maxHeight: '68vh', overflowY: 'auto', paddingRight: 4 }}>
          <Alert
            type="info"
            showIcon
            message="约 60 秒完成 8 道题：登录用户提交后自动发放 +30 次/日提问额度（当前每户限领 1 次）；游客提交后登录也可补领。"
          />

          <div>
            <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>Q1. 你的当前备考阶段与目标学科（必答）</div>
            <Radio.Group value={q1Stage} onChange={(e) => setQ1Stage(e.target.value)} options={STAGES} />
            <Select
              style={{ width: '100%', marginTop: 8 }}
              value={q1Disc}
              onChange={setQ1Disc}
              options={DISCIPLINES.map((x) => ({ value: x, label: x }))}
            />
          </div>

          <div>
            <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>Q2. 你最常使用或最需要哪些功能？（最多选 3 项）</div>
            <Checkbox.Group
              value={q2Needs}
              onChange={(vals) => setQ2Needs(vals.slice(0, 3))}
              options={NEEDS}
              style={{ display: 'flex', flexDirection: 'column', gap: 4 }}
            />
          </div>

          <div>
            <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>Q3. 各核心模块满意度打分（1~5 星）</div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(210px, 1fr))', gap: 8, fontSize: 12 }}>
              <div>AI 问答精准度：<Rate value={q3Chat} onChange={setQ3Chat} /></div>
              <div>多维直查与对比：<Rate value={q3Query} onChange={setQ3Query} /></div>
              <div>2027 波动风险预测：<Rate value={q3Forecast} onChange={setQ3Forecast} /></div>
              <div>关注订阅与异动雷达：<Rate value={q3Feed} onChange={setQ3Feed} /></div>
            </div>
          </div>

          <div>
            <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>Q4. 查看「2027 涨分风险/爆冷预测」时，你最看重什么？</div>
            <Radio.Group
              value={q4Trust}
              onChange={(e) => setQ4Trust(e.target.value)}
              options={TRUST_OPTS}
              style={{ display: 'flex', flexDirection: 'column', gap: 4 }}
            />
          </div>

          <div>
            <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>Q5. 数据缺口/报错众包（选填，填写后自动进入纠错队列）</div>
            <Space direction="vertical" style={{ width: '100%' }} size={6}>
              <Input
                size="small"
                placeholder="缺失或数据有误的院校（如：某某大学 085400）"
                value={q5School}
                onChange={(e) => setQ5School(e.target.value)}
              />
              <Input
                size="small"
                placeholder="具体缺失项或官网公告链接（如：缺2027复试占比/官网URL）"
                value={q5Detail}
                onChange={(e) => setQ5Detail(e.target.value)}
              />
            </Space>
          </div>

          <div>
            <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>Q6. 目前使用中最困扰你的断点是？</div>
            <Select
              style={{ width: '100%' }}
              value={q6Pain}
              onChange={setQ6Pain}
              options={PAIN_OPTS.map((x) => ({ value: x, label: x }))}
            />
          </div>

          <div>
            <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>Q7. 若推出更高频的深度监控与调剂匹配服务，你倾向哪种方式？</div>
            <Radio.Group
              value={q7Pay}
              onChange={(e) => setQ7Pay(e.target.value)}
              options={PAY_OPTS}
              style={{ display: 'flex', flexDirection: 'column', gap: 4 }}
            />
          </div>

          <div>
            <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>Q8. 你还有哪些最想让我们立刻补上的功能？（选填）</div>
            <Input.TextArea
              rows={2}
              maxLength={300}
              placeholder="欢迎写下任何功能建议…"
              value={q8Suggest}
              onChange={(e) => setQ8Suggest(e.target.value)}
            />
          </div>

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, paddingTop: 6 }}>
            <Button onClick={onClose}>取消</Button>
            <Button type="primary" loading={busy} onClick={submit} data-testid="survey-submit-btn">
              {authName ? '提交问卷并领 +30 次/日额度' : '提交问卷（登录后可领额度）'}
            </Button>
          </div>
        </div>
      )}
    </Modal>
  )
}
