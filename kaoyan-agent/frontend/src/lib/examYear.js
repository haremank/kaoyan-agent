// Wave 6: 集中计算默认目标考季（12月26日初试结束后自动切至下一考季）
export function defaultExamYear(now = new Date()) {
  const y = now.getFullYear()
  const m = now.getMonth() + 1
  const d = now.getDate()
  return (m === 12 && d >= 26) ? y + 2 : y + 1
}

export function examYearOptions(now = new Date()) {
  const def = defaultExamYear(now)
  return [def - 1, def, def + 1].map((y) => ({ value: y, label: `${y} 考季` }))
}
