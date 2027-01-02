import React, { useCallback, useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert, Button, Drawer, Form, Input, InputNumber, Select, Space, Switch,
  Table, Tabs, Tag, Typography, message,
} from 'antd'
import { Bookmark, ShieldCheck, MessageSquareWarning, LogOut, Trash2 } from 'lucide-react'
import {
  ApiError, DeviceSessionItem, FeedbackTicketItem, LimitsSummary, WatchlistBucket,
  WatchlistItem, getPlatformToken, onPlatformAuthLogout, platformApi, setPlatformToken,
} from '../lib/platformApi'

interface PlatformHubProps {
  open: boolean
  onClose: () => void
}

const BUCKET_META: Record<WatchlistBucket, { label: string; color: string }> = {
  REACH: { label: '冲刺', color: 'volcano' },
  MATCH: { label: '稳妥', color: 'blue' },
  SAFE: { label: '保底', color: 'green' },
}

const STATUS_COLOR: Record<string, string> = {
  new: 'default',
  triaged: 'processing',
  investigating: 'processing',
  reproduced: 'warning',
  fix_ready: 'gold',
  pr_open: 'cyan',
  verified: 'green',
  closed: 'success',
  wontfix: 'default',
  blocked: 'error',
}

export default function PlatformHub({ open, onClose }: PlatformHubProps) {
  const qc = useQueryClient()
  const [token, setToken] = useState<string>(() => getPlatformToken())
  const [loginLoading, setLoginLoading] = useState(false)
  const [wlForm] = Form.useForm()
  const [fbForm] = Form.useForm()

  useEffect(() => {
    if (open) {
      const latest = getPlatformToken()
      if (latest !== token) setToken(latest)
    }
  }, [open, token])

  const clearLocalSessionState = useCallback(() => {
    setPlatformToken('')
    setToken('')
    try {
      localStorage.removeItem('ky_token')
      localStorage.removeItem('ky_name')
      localStorage.removeItem('ky_tier')
      window.dispatchEvent(new CustomEvent('ky-auth-change'))
    } catch { /* ignore */ }
    qc.removeQueries({ queryKey: ['platform'] })
  }, [qc])

  const handleError = useCallback((e: unknown, fallback = '操作失败') => {
    if (e instanceof ApiError && e.status === 401) {
      clearLocalSessionState()
      message.warning('登录已过期，请重新登录')
      return
    }
    message.error(e instanceof Error ? e.message : fallback)
  }, [clearLocalSessionState])

  const { data: hubData, isFetching: busy, isError: hubError, error: hubErrObj, refetch } = useQuery({
    queryKey: ['platform', 'hub', token],
    enabled: Boolean(open && token),
    staleTime: 30_000,
    queryFn: async () => {
      const [wl, fb, ss, lm] = await Promise.all([
        platformApi.listWatchlist(),
        platformApi.myFeedback(),
        platformApi.listSessions(),
        platformApi.limitsMe(),
      ])
      return {
        watchlist: (wl.items || []) as WatchlistItem[],
        tickets: (fb.items || []) as FeedbackTicketItem[],
        sessions: (ss.items || []) as DeviceSessionItem[],
        limits: lm as LimitsSummary,
      }
    },
  })

  const watchlist = hubData?.watchlist || []
  const tickets = hubData?.tickets || []
  const sessions = hubData?.sessions || []
  const limits = hubData?.limits || null

  const loadAll = useCallback(async () => {
    if (!getPlatformToken()) return
    try {
      await refetch({ throwOnError: true })
    } catch (e) {
      handleError(e, '加载失败')
    }
  }, [refetch, handleError])

  useEffect(() => onPlatformAuthLogout(() => {
    clearLocalSessionState()
  }), [clearLocalSessionState])

  const handleLogin = async (values: { username: string; password: string }) => {
    setLoginLoading(true)
    try {
      const res = await platformApi.login(values.username, values.password)
      setPlatformToken(res.accessToken)
      setToken(res.accessToken)
      message.success(`已登录个人志愿本：${res.user.name}`)
    } catch (e) {
      message.error(e instanceof Error ? e.message : '登录失败')
    } finally {
      setLoginLoading(false)
    }
  }

  const handleLogout = async () => {
    try { await platformApi.logout() } catch { /* ignore */ }
    try {
      localStorage.removeItem('ky_token')
      localStorage.removeItem('ky_name')
      localStorage.removeItem('ky_tier')
    } catch { /* ignore */ }
    clearLocalSessionState()
  }

  const handleAddWatch = async (v: {
    bucket: WatchlistBucket
    school: string
    majorCode?: string
    majorName?: string
    targetScore?: number
    note?: string
    subscribeNotices?: boolean
  }) => {
    try {
      await platformApi.upsertWatchlist({ ...v, examYear: new Date().getMonth() + 1 === 12 && new Date().getDate() >= 26 ? new Date().getFullYear() + 2 : new Date().getFullYear() + 1 })
      wlForm.resetFields()
      message.success('已加入个人志愿清单')
      await loadAll()
    } catch (e) {
      handleError(e, '添加失败')
    }
  }

  const handleDeleteWatch = async (id: number) => {
    try {
      await platformApi.deleteWatchlist(id)
      message.success('已移除')
      await loadAll()
    } catch (e) {
      handleError(e, '移除失败')
    }
  }

  const handleFeedback = async (v: {
    fbType: string
    school?: string
    majorCode?: string
    title: string
    summary?: string
  }) => {
    try {
      const res = await platformApi.submitFeedback({ ...v, examYear: new Date().getMonth() + 1 === 12 && new Date().getDate() >= 26 ? new Date().getFullYear() + 2 : new Date().getFullYear() + 1 })
      fbForm.resetFields()
      message.success(`已立案：${res.ticket_id}`)
      await loadAll()
    } catch (e) {
      handleError(e, '提交工单失败')
    }
  }

  const handleKick = async (sid: string) => {
    const isCurrent = sessions.some(s => s.sid === sid && s.current)
    try {
      await platformApi.kickSession(sid)
      if (isCurrent) {
        clearLocalSessionState()
        message.info('当前设备已下线')
        return
      }
      message.success('已强制下线该设备')
      await loadAll()
    } catch (e) {
      handleError(e, '下线失败')
    }
  }

  return (
    <Drawer
      title="个人志愿本（志愿 · 反馈 · 设备）"
      open={open}
      onClose={onClose}
      width={Math.min(680, typeof window !== 'undefined' ? window.innerWidth : 680)}
      extra={token ? (
        <Button size="small" icon={<LogOut size={14} />} onClick={handleLogout}>退出</Button>
      ) : null}
    >
      {!token ? (
        <div style={{ maxWidth: 360, margin: '24px auto' }}>
          <Typography.Paragraph type="secondary">
            使用现有账号登录 Java 控制面（RS256 JWT + MySQL 8.0 + Redis 7），管理个人志愿清单、追踪纠错进度与多端会话安全。
          </Typography.Paragraph>
          <Form layout="vertical" onFinish={handleLogin}>
            <Form.Item name="username" label="用户名" rules={[{ required: true }]}>
              <Input autoComplete="username" placeholder="输入用户名" />
            </Form.Item>
            <Form.Item name="password" label="密码" rules={[{ required: true }]}>
              <Input.Password autoComplete="current-password" placeholder="输入密码" />
            </Form.Item>
            <Button type="primary" htmlType="submit" block loading={loginLoading}>
              登录工作台
            </Button>
          </Form>
        </div>
      ) : (
        <>
          {hubError && (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              message="个人志愿本加载失败"
              description={hubErrObj instanceof Error ? hubErrObj.message : '网络异常，请重试'}
              action={<Button size="small" onClick={() => loadAll()}>重试</Button>}
            />
          )}
          {limits && (
            <Space style={{ marginBottom: 12 }} wrap>
              <Tag color="blue">等级：{limits.tier.toUpperCase()}</Tag>
              <Tag>日限额：{limits.limits.ask_per_day === 0 ? '不限' : limits.limits.ask_per_day}</Tag>
              <Tag>今日已用：{limits.usage.asks_today}</Tag>
              <Tag color="green">
                剩余：{limits.usage.remaining_today < 0 ? '不限' : limits.usage.remaining_today}
              </Tag>
            </Space>
          )}
          <Tabs
            items={[
              {
                key: 'watchlist',
                label: (<span><Bookmark size={14} style={{ marginRight: 4, verticalAlign: -2 }} />志愿清单</span>),
                children: (
                  <>
                    <Form form={wlForm} layout="inline" onFinish={handleAddWatch} style={{ gap: 8, marginBottom: 12, flexWrap: 'wrap' }}>
                      <Form.Item name="bucket" initialValue="MATCH">
                        <Select style={{ width: 88 }} options={[
                          { value: 'REACH', label: '冲刺' },
                          { value: 'MATCH', label: '稳妥' },
                          { value: 'SAFE', label: '保底' },
                        ]} />
                      </Form.Item>
                      <Form.Item name="school" rules={[{ required: true, message: '填学校' }]}>
                        <Input placeholder="院校（如 北京大学）" style={{ width: 150 }} />
                      </Form.Item>
                      <Form.Item name="majorCode">
                        <Input placeholder="专业码 081200" style={{ width: 120 }} />
                      </Form.Item>
                      <Form.Item name="targetScore">
                        <InputNumber placeholder="目标分" min={100} max={500} style={{ width: 92 }} />
                      </Form.Item>
                      <Form.Item name="subscribeNotices" valuePropName="checked" initialValue>
                        <Switch checkedChildren="订阅" unCheckedChildren="不订" />
                      </Form.Item>
                      <Button type="primary" htmlType="submit">添加</Button>
                    </Form>
                    <Table<WatchlistItem>
                      rowKey="id"
                      size="small"
                      loading={busy}
                      dataSource={watchlist}
                      pagination={false}
                      scroll={{ x: 'max-content' }}
                      columns={[
                        {
                          title: '档位', dataIndex: 'bucket', width: 70,
                          render: (b: WatchlistBucket) => <Tag color={BUCKET_META[b]?.color}>{BUCKET_META[b]?.label || b}</Tag>,
                        },
                        { title: '院校', dataIndex: 'school' },
                        { title: '专业码', dataIndex: 'major_code', width: 90 },
                        { title: '目标分', dataIndex: 'target_score', width: 76 },
                        {
                          title: '操作', width: 64,
                          render: (_, r) => (
                            <Button type="text" danger size="small" icon={<Trash2 size={14} />} onClick={() => handleDeleteWatch(r.id)} />
                          ),
                        },
                      ]}
                    />
                  </>
                ),
              },
              {
                key: 'feedback',
                label: (<span><MessageSquareWarning size={14} style={{ marginRight: 4, verticalAlign: -2 }} />反馈进度</span>),
                children: (
                  <>
                    <Form form={fbForm} layout="vertical" onFinish={handleFeedback} style={{ marginBottom: 16 }}>
                      <Space wrap style={{ width: '100%' }}>
                        <Form.Item name="fbType" initialValue="data_error" label="类型" style={{ marginBottom: 8 }}>
                          <Select style={{ width: 120 }} options={[
                            { value: 'data_error', label: '数据勘误' },
                            { value: 'bug', label: '功能问题' },
                            { value: 'suggest', label: '建议' },
                          ]} />
                        </Form.Item>
                        <Form.Item name="school" label="院校" style={{ marginBottom: 8 }}>
                          <Input placeholder="可选" style={{ width: 140 }} />
                        </Form.Item>
                        <Form.Item name="majorCode" label="专业码" style={{ marginBottom: 8 }}>
                          <Input placeholder="可选" style={{ width: 110 }} />
                        </Form.Item>
                      </Space>
                      <Form.Item name="title" label="标题" rules={[{ required: true, max: 200 }]} style={{ marginBottom: 8 }}>
                        <Input placeholder="简述问题（提交后可在此追踪处理状态）" />
                      </Form.Item>
                      <Form.Item name="summary" label="详情" rules={[{ max: 1000 }]} style={{ marginBottom: 8 }}>
                        <Input.TextArea rows={2} placeholder="可选：补充年份/错误值/来源链接" />
                      </Form.Item>
                      <Button type="primary" htmlType="submit">提交工单</Button>
                    </Form>
                    <Table<FeedbackTicketItem>
                      rowKey="id"
                      size="small"
                      loading={busy}
                      dataSource={tickets}
                      pagination={false}
                      scroll={{ x: 'max-content' }}
                      columns={[
                        { title: '工单号', dataIndex: 'id', width: 130 },
                        { title: '标题', dataIndex: 'title' },
                        {
                          title: '状态', dataIndex: 'status', width: 100,
                          render: (s: string) => <Tag color={STATUS_COLOR[s] || 'default'}>{s}</Tag>,
                        },
                        { title: '修正版本', dataIndex: 'resolved_release', width: 100 },
                      ]}
                    />
                  </>
                ),
              },
              {
                key: 'sessions',
                label: (<span><ShieldCheck size={14} style={{ marginRight: 4, verticalAlign: -2 }} />设备安全</span>),
                children: (
                  <Table<DeviceSessionItem>
                    rowKey="sid"
                    size="small"
                    loading={busy}
                    dataSource={sessions}
                    pagination={false}
                    scroll={{ x: 'max-content' }}
                    columns={[
                      {
                        title: '设备', dataIndex: 'ua', ellipsis: true,
                        render: (ua: string, r) => (
                          <span>{r.current && <Tag color="green">当前</Tag>}{ua || r.sid}</span>
                        ),
                      },
                      { title: 'IP', dataIndex: 'ip', width: 120 },
                      {
                        title: '操作', width: 80,
                        render: (_, r) => (
                          <Button type="link" danger size="small" onClick={() => handleKick(r.sid)}>
                            下线
                          </Button>
                        ),
                      },
                    ]}
                  />
                ),
              },
            ]}
          />
        </>
      )}
    </Drawer>
  )
}
