import { describe, it, expect } from 'vitest'
import { buildCompareSharePayload } from '../compareShare'

describe('compareShare.js', () => {
  it('merges forecasts and flattens per-item citations with caps', () => {
    const compareData = {
      groups: [{
        key: '11408',
        items: Array.from({ length: 15 }, (_, i) => ({
          school: `学校${i}`,
          major_code: '085404',
          major_name: '计算机技术',
          year: 2025,
          yuanxian: 350 + i,
          natline: 260,
          study_mode: '全日制',
          citations: [{ url: `https://ex/${i}`, evidence_ref: `ref-${i}` }, { url: `https://ex/${i}b`, evidence_ref: `ref-${i}b` }],
        })),
      }],
    }
    const res = buildCompareSharePayload(compareData, {
      '学校0::085404': { risk_tier: '稳', w_q10: 10, w_q50: 20, w_q90: 30, abstain_reason: null },
    })
    expect(res.items).toHaveLength(12)
    expect(res.items[0].risk_tier).toBe('稳')
    expect(res.items[1].risk_tier).toBeUndefined()
    expect(res.citations.length).toBeLessThanOrEqual(24)
    expect(res.citations[0].year).toBe(2025)
  })
})
