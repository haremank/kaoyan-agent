// R2-F.6 + UI Redesign：考研关键里程碑时间轴（实时倒计时 + 进度条 + 分阶段行动清单 + .ics 日历导出）
import React, { useMemo, useState } from 'react'
import { Button, message } from 'antd'
import {
  Calendar, CheckCircle2, Clock, Download, FileText, GraduationCap,
  Award, Compass, BookOpen, Sparkles,
} from 'lucide-react'

function _examCycle(now = new Date()) {
  // 9 月起进入下一届考研周期（例：2026-09 起为 2027 考研周期）
  const examYear = now.getMonth() >= 8 ? now.getFullYear() + 1 : now.getFullYear()
  const y = (offset) => examYear + offset
  const pad = (n) => String(n).padStart(2, '0')
  const mk = (year, month, day, title, windowLabel, desc, tip, icon) => ({
    year,
    month: `${pad(month)}月`,
    dateLabel: `${year}年${month}月${day}日`,
    windowLabel,
    dt: `${year}${pad(month)}${pad(day)}`,
    dateObj: new Date(year, month - 1, day),
    title,
    desc,
    tip,
    icon,
  })
  return {
    examYear,
    items: [
      mk(
        y(-1), 9, 15,
        '招生简章与考试大纲发布',
        '约 9 月中下旬',
        '各高校陆续公布当年招生简章、专业目录、推免人数与自命题大纲。',
        '重点核对改考科目（如改考 408）与统考净计划变动。',
        BookOpen,
      ),
      mk(
        y(-1), 10, 10,
        '研招网正式网报与网上确认',
        '10 月中下旬 · 11 月初确认',
        '登录中国研究生招生信息网完成正式报名、缴费及报考点网上确认。',
        '确认阶段须按省考试院要求上传学籍/户籍材料，逾期不补。',
        FileText,
      ),
      mk(
        y(-1), 12, 19,
        '全国硕士研究生统考初试',
        '12 月倒数第二个周末',
        '考前约 10 天开放研招网准考证打印，周末两天完成全部初试科目。',
        '多打印 2 份准考证留存至复试阶段，提前规划考点交通住宿。',
        GraduationCap,
      ),
      mk(
        y(0), 2, 24,
        '初试成绩公布与成绩复核',
        '约 2 月下旬',
        '各省市教育考试院及招生单位开放初试查分，复核窗口通常仅 2–3 天。',
        '出分后可立即使用左侧「多维数据直查 → 复试模拟器」定位排名区间。',
        Award,
      ),
      mk(
        y(0), 3, 15,
        '34 所自划线 · 国家线与一志愿复试',
        '3 月中旬 – 4 月初',
        '教育部公布国家线，34 所自划线及各院校陆续公布院线并组织一志愿复试。',
        '同步准备简历、成绩单、英语口语与专业课核心问答。',
        Sparkles,
      ),
      mk(
        y(0), 4, 8,
        '全国调剂服务系统开放',
        '约 4 月上旬 – 4 月底',
        '研招网调剂意向采集与正式调剂系统开放，可同时填报 3 个平行志愿。',
        '优先筛选一志愿生源不足、同初试科目且锁志愿时间短的院校。',
        Compass,
      ),
    ],
  }
}

function _buildIcs(feed = [], subs = []) {
  const { items } = _examCycle()
  const lines = [
    'BEGIN:VCALENDAR',
    'VERSION:2.0',
    'PRODID:-//kaoyan-agent//ExamCalendar//CN',
    'X-WR-CALNAME:考研备考关键时间轴',
  ]
  const subTxt = subs.map(s => s.school || s.major_code || s.topic).filter(Boolean).slice(0, 6).join('、')
  items.forEach((m, idx) => {
    lines.push(
      'BEGIN:VEVENT',
      `UID:ky-milestone-${m.dt}-${idx}@kaoyan-agent`,
      `DTSTART;VALUE=DATE:${m.dt}`,
      `SUMMARY:【考研里程碑】${m.title}${subTxt ? ` (${subTxt})` : ''}`,
      `DESCRIPTION:${m.desc} ${m.tip}`,
      'END:VEVENT',
    )
  })
  ;(feed || []).slice(0, 8).forEach((f, idx) => {
    const dt = String(f.created_at || '').replace(/-/g, '').slice(0, 8)
    if (!/^\d{8}$/.test(dt)) return
    lines.push(
      'BEGIN:VEVENT',
      `UID:ky-feed-${f.id || idx}@kaoyan-agent`,
      `DTSTART;VALUE=DATE:${dt}`,
      `SUMMARY:${String(f.title || '院校动态').replace(/[\r\n]/g, ' ')}`,
      'END:VEVENT',
    )
  })
  lines.push('END:VCALENDAR')
  return lines.join('\r\n')
}

export default function ExamCalendarBoard({ feed = [], subs = [] }) {
  const [exported, setExported] = useState(false)
  const { examYear, items, nextIdx, doneCount, daysToNext } = useMemo(() => {
    const now = new Date()
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate())
    const cycle = _examCycle(today)
    let firstUpcoming = cycle.items.findIndex((m) => m.dateObj >= today)
    if (firstUpcoming === -1) firstUpcoming = cycle.items.length
    const nextItem = cycle.items[firstUpcoming] || null
    const diffDays = nextItem
      ? Math.max(0, Math.round((nextItem.dateObj.getTime() - today.getTime()) / 86400000))
      : null
    return {
      examYear: cycle.examYear,
      items: cycle.items,
      nextIdx: firstUpcoming,
      doneCount: firstUpcoming,
      daysToNext: diffDays,
    }
  }, [])

  const pctDone = Math.round((doneCount / items.length) * 100)
  const nextMilestone = items[nextIdx] || null

  const downloadIcs = () => {
    try {
      const blob = new Blob([_buildIcs(feed, subs)], { type: 'text/calendar;charset=utf-8' })
      const u = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = u
      a.download = `kaoyan-${examYear}-schedule.ics`
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
      URL.revokeObjectURL(u)
      setExported(true)
      message.success('已导出 .ics 日历文件，可直接导入手机或电脑日历')
      setTimeout(() => setExported(false), 2500)
    } catch {
      message.error('日历导出失败，请稍后重试')
    }
  }

  return (
    <div className="ky-cal-board" data-testid="exam-calendar-board">
      <div className="ky-cal-hero">
        <div className="ky-cal-hero-top">
          <div>
            <div className="ky-cal-badge">
              <Calendar size={12} className="ky-ic" />
              <span>{examYear} 考研备考周期</span>
            </div>
            <h3 className="ky-cal-hero-title">
              {nextMilestone ? (
                daysToNext === 0
                  ? <>今日关键节点 · <span>{nextMilestone.title}</span></>
                  : <>距离「{nextMilestone.title}」还有 <span className="ky-cal-days">{daysToNext}</span> 天</>
              ) : (
                <>本年度核心节点已全部完成</>
              )}
            </h3>
            <p className="ky-cal-hero-sub">
              {nextMilestone
                ? `参考节点：${nextMilestone.dateLabel}（${nextMilestone.windowLabel}）`
                : '可提前关注新一届招生简章与目标院校复试政策变动'}
            </p>
          </div>
          <Button
            type="primary"
            size="small"
            icon={<Download size={13} className="ky-ic" />}
            onClick={downloadIcs}
            data-testid="export-ics-btn"
            className="ky-cal-export-btn"
          >
            {exported ? '已导出日历' : '导出 .ics 日历'}
          </Button>
        </div>
        <div className="ky-cal-progress-wrap">
          <div className="ky-cal-progress-meta">
            <span>周期进度</span>
            <span>已完成 {doneCount} / {items.length} 个关键阶段（{pctDone}%）</span>
          </div>
          <div className="ky-cal-progress-track" aria-hidden="true">
            <div className="ky-cal-progress-fill" style={{ width: `${pctDone}%` }} />
          </div>
        </div>
      </div>

      <ol className="ky-cal-timeline">
        {items.map((m, idx) => {
          const state = idx < nextIdx ? 'done' : (idx === nextIdx ? 'next' : 'future')
          const IconComp = m.icon
          return (
            <li key={m.dt} className={`ky-cal-step is-${state}`}>
              <div className="ky-cal-rail" aria-hidden="true">
                <span className="ky-cal-node">
                  {state === 'done'
                    ? <CheckCircle2 size={15} className="ky-ic" />
                    : <IconComp size={14} className="ky-ic" />}
                </span>
                {idx < items.length - 1 && <span className="ky-cal-line" />}
              </div>
              <div className="ky-cal-card">
                <div className="ky-cal-card-head">
                  <span className="ky-cal-month">{m.year} · {m.month}</span>
                  <strong className="ky-cal-step-title">{m.title}</strong>
                  <span className={`ky-cal-status is-${state}`}>
                    {state === 'done'
                      ? '已完成'
                      : (state === 'next'
                        ? (daysToNext === 0 ? '今日节点' : `还有 ${daysToNext} 天`)
                        : m.windowLabel)}
                  </span>
                </div>
                <p className="ky-cal-desc">{m.desc}</p>
                <div className="ky-cal-tip">
                  <Clock size={12} className="ky-ic" />
                  <span>{m.tip}</span>
                </div>
              </div>
            </li>
          )
        })}
      </ol>

      <div className="ky-cal-footnote">
        注：时间轴按教育部历年常规考研日程推演，具体日期请以中国研究生招生信息网（yz.chsi.com.cn）及目标院校当年官方公告为准。
      </div>
    </div>
  )
}
