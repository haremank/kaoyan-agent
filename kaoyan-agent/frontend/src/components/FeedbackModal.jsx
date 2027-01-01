// 主页独立反馈与数据纠错弹窗（直通 feedback 表 + ops.db data_error 队列）
import React, { useState } from 'react'
import { Input, Modal, Select, Space, message } from 'antd'
import { ky } from '../lib/client'

const FB_TYPES = [
  { value: 'data_error', label: '数据报错（分数线/名额/科目有误）' },
  { value: 'missing_data', label: '缺库补充（找不到某校/某专业）' },
  { value: 'citation_bad', label: '引用/官网链接失效或匹配错位' },
  { value: 'feature', label: '功能建议 / 体验优化' },
  { value: 'other', label: '其他问题' },
]

export default function FeedbackModal({ open, onClose }) {
  const [fbType, setFbType] = useState('data_error')
  const [school, setSchool] = useState('')
  const [majorCode, setMajorCode] = useState('')
  const [year, setYear] = useState('2027')
  const [comment, setComment] = useState('')
  const [contact, setContact] = useState('')
  const [busy, setBusy] = useState(false)

  const submit = async () => {
    const c = comment.trim()
    if (c.length < 2) {
      message.warning('请至少填写 2 个字的反馈说明')
      return
    }
    setBusy(true)
    try {
      const r = await ky('/api/feedback/direct', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          fb_type: fbType,
          school: school.trim(),
          major_code: majorCode.trim(),
          year: year.trim(),
          comment: c,
          contact: contact.trim(),
        }),
      })
      if (r.ok) {
        message.success('感谢反馈！已录入并同步进入排查队列，核实修复后会在「关注动态」通知你。')
        setComment('')
        setSchool('')
        setMajorCode('')
        onClose?.()
      } else {
        const d = await r.json().catch(() => ({}))
        message.error(d.detail || '提交失败，请稍后重试')
      }
    } catch {
      message.error('网络异常，提交失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal
      open={open}
      onCancel={onClose}
      onOk={submit}
      confirmLoading={busy}
      okText="提交反馈"
      cancelText="取消"
      title="主页反馈与数据纠错"
      width={480}
      data-testid="homepage-feedback-modal"
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div>
          <div style={{ fontSize: 12, color: 'var(--ky-text-muted)', marginBottom: 4 }}>反馈类型</div>
          <Select
            style={{ width: '100%' }}
            value={fbType}
            onChange={setFbType}
            options={FB_TYPES}
          />
        </div>
        <Space style={{ width: '100%' }} size={8}>
          <Input
            style={{ flex: 1 }}
            placeholder="相关院校全称（选填，如：兰州大学）"
            value={school}
            onChange={(e) => setSchool(e.target.value)}
          />
          <Input
            style={{ width: 120 }}
            placeholder="专业码(选填)"
            value={majorCode}
            onChange={(e) => setMajorCode(e.target.value)}
          />
          <Input
            style={{ width: 80 }}
            placeholder="年份"
            value={year}
            onChange={(e) => setYear(e.target.value)}
          />
        </Space>
        <Input.TextArea
          rows={4}
          maxLength={400}
          showCount
          placeholder="请详细描述遇到的数据错误、缺失学校/官网链接或产品建议…"
          value={comment}
          onChange={(e) => setComment(e.target.value)}
        />
        <Input
          placeholder="联系方式（选填，邮箱/微信，仅用于问题核对）"
          value={contact}
          onChange={(e) => setContact(e.target.value)}
        />
      </div>
    </Modal>
  )
}
