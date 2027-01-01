// 对比分享 payload：把 compare API 的单数 citation 归一为顶层 citations，
// 并附带已加载的 2027 预测快照。后端只接受顶层 citations（_COMPARE_CITE_KEYS）。
export function buildCompareSharePayload(compareData, forecastsByKey = {}) {
  const items = []
  const citations = []
  for (const g of (compareData?.groups || [])) {
    for (const it of (g.items || [])) {
      if (items.length >= 12) break
      const fk = `${it.school}::${it.major_code}`
      const snap = forecastsByKey[fk] || null
      const itemCitations = it.citations || it.evidence || (it.citation ? [it.citation] : [])
      if (Array.isArray(itemCitations)) {
        for (const c of itemCitations) {
          if (c && typeof c === 'object') {
            citations.push({
              ...c,
              year: c.year ?? it.year,
              major_code: c.major_code || it.major_code,
            })
          }
        }
      }
      items.push({
        school: it.school,
        major_code: it.major_code,
        major_name: it.major_name,
        year: it.year,
        yuanxian: it.yuanxian,
        natline: it.natline,
        study_mode: it.study_mode,
        subject_scheme: g.key,
        ...(snap ? {
          risk_tier: snap.risk_tier,
          w_q10: snap.w_q10,
          w_q50: snap.w_q50,
          w_q90: snap.w_q90,
          abstain_reason: snap.abstain_reason,
        } : {}),
      })
    }
  }
  return { items, citations: citations.slice(0, 24) }
}
