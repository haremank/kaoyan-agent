// R50: UI 常量（原 App.jsx 顶部常量块）。
// R33：生成参数选项（composer chip 与设置面板共用同一份定义/同一份 state）
// W5b：快慢轨二档 pill（主输入舱唯一模式入口；effort/web 下沉高级选项）
export const EFFORT_OPTS = [
  { label: 'low', value: 'low' },
  { label: 'med', value: 'med' },
  { label: 'high', value: 'high' },
]
export const labelOf = (opts, v) => (opts.find(o => o.value === v) || opts[0]).label

// R34：每用户专属记忆（与后端 _MEM_CAP 一致；只显示本人条目，无任何跨用户入口）
// MEMORY-20261116-01：后端事实键化（slot:school/slot:majors/slot:year）+ 线程级摘要 session
export const MEM_CAP = 50
export const MEM_KIND = { slot: '关注', 'slot:school': '关注·院校', 'slot:majors': '关注·专业',
                          'slot:year': '关注·年份', session: '会话', summary: '结论', note: '笔记' }
// 设置抽屉六大分区（通用 / 个性化 / 个人资料 / 订阅套餐 / 数据隐私 / 帮助与反馈）
export const SET_SECTIONS = [
  { key: 'general', label: '通用' },
  { key: 'personal', label: '个性化' },
  { key: 'profile', label: '个人资料' },
  { key: 'plan', label: '订阅套餐' },
  { key: 'data', label: '数据隐私' },
  { key: 'help', label: '帮助与反馈' },
]

export const GRADE_COLOR = (grade) => {
  if (!grade) return 'default'
  if (grade.includes('官')) return 'green'
  if (grade.includes('双源')) return 'blue'
  return 'orange'
}

// R45：账号等级（游客不入库；user/vip/admin 对应 users.role）
export const TIER_LABEL = { guest: '游客', user: '普通用户', vip: 'VIP', admin: '管理员' }
export const TIER_COLOR = { guest: 'default', user: 'blue', vip: 'gold', admin: 'purple' }
export const GITHUB_URL = 'https://github.com/haremank'
export const FEEDBACK_URL = 'https://github.com/haremank/kaoyan-agent/issues'

// 侧栏用户头像：英文取前两位大写，中文取首字，游客用「游」
export function _initials(name) {
  const s = (name || '').trim()
  if (!s) return '游'
  return /^[A-Za-z]/.test(s) ? s.slice(0, 2).toUpperCase() : s.slice(0, 1)
}
