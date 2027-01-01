import { describe, expect, it } from 'vitest'
import {
  cleanCopyCellText,
  normalizeMarkdownLinks,
  sanitizeHref,
  splitCleanUrl,
  splitMarkdownBlocks,
} from '../../components/MarkdownBlock'
import { completeStreamingMarkdown } from '../markdownRemend'
import { _safeUrl } from '../client'

describe('MarkdownBlock URL CJK boundary sanitization', () => {
  it('strips trailing Chinese closing parenthesis and fullwidth period from bare URL', () => {
    const raw = '来源：学校研究生招生网页面（http://gszs.hust.edu.cn/info/1106/4073.htm）。'
    const out = normalizeMarkdownLinks(raw)
    expect(out).toBe('来源：学校研究生招生网页面（<http://gszs.hust.edu.cn/info/1106/4073.htm>）。')
  })

  it('handles ASCII parentheses and Chinese curly quotes around bare URLs', () => {
    expect(normalizeMarkdownLinks('见官网 (http://gszs.hust.edu.cn/info/1106/4073.htm)。')).toBe(
      '见官网 (<http://gszs.hust.edu.cn/info/1106/4073.htm>)。',
    )
    expect(normalizeMarkdownLinks('详见“https://yz.chsi.com.cn/kyzx/”。')).toBe(
      '详见“<https://yz.chsi.com.cn/kyzx/>”。',
    )
  })

  it('keeps balanced ASCII parentheses inside URL while stripping outer parenthesis and punctuation', () => {
    const { clean, trailing } = splitCleanUrl('https://en.wikipedia.org/wiki/Foo_(bar)).')
    expect(clean).toBe('https://en.wikipedia.org/wiki/Foo_(bar)')
    expect(trailing).toBe(').')
  })

  it('strips trailing Chinese punctuation from href and _safeUrl directly', () => {
    expect(sanitizeHref('http://gszs.hust.edu.cn/info/1106/4073.htm）。')).toBe(
      'http://gszs.hust.edu.cn/info/1106/4073.htm',
    )
    expect(sanitizeHref('https://yz.chsi.com.cn/kyzx/kp/2026.html】、')).toBe(
      'https://yz.chsi.com.cn/kyzx/kp/2026.html',
    )
    expect(sanitizeHref('javascript:alert(1)')).toBeUndefined()
    expect(_safeUrl('http://gszs.hust.edu.cn/info/1106/4073.htm）。')).toBe(
      'http://gszs.hust.edu.cn/info/1106/4073.htm',
    )
    expect(_safeUrl('javascript:alert(1)')).toBeUndefined()
  })

  it('does not touch URLs inside inline code or fenced code blocks', () => {
    const raw = '示例：`http://example.com/a）。` 与\n```\nhttp://example.com/b）。\n```'
    expect(normalizeMarkdownLinks(raw)).toBe(raw)
  })

  it('preserves explicit markdown links cleanly', () => {
    const raw = '详见 [华中科技大学招生网](http://gszs.hust.edu.cn/info/1106/4073.htm)。'
    expect(normalizeMarkdownLinks(raw)).toBe(raw)
  })

  it('splits long markdown into memoizable blocks without breaking fenced code blocks', () => {
    const p1 = '第一段'.repeat(120)
    const code = '```python\ndef a():\n    return 1\n\ndef b():\n    return 2\n```'
    const p2 = '最后一段内容'
    const blocks = splitMarkdownBlocks(`${p1}\n\n${code}\n\n${p2}`)
    expect(blocks.length).toBe(3)
    expect(blocks[0]).toBe(p1)
    expect(blocks[1]).toBe(code)
    expect(blocks[2]).toBe(p2)
  })

  it('splits short markdown (<400 chars) without waiting for a length cliff', () => {
    const blocks = splitMarkdownBlocks('短段落一\n\n短段落二')
    expect(blocks).toEqual(['短段落一', '短段落二'])
  })

  it('does not wrap bare URLs inside an unclosed streaming fenced code block', () => {
    const raw = '说明\n```bash\ncurl https://example.com/a）。\nline2'
    expect(normalizeMarkdownLinks(raw)).toBe(raw)
  })

  it('closes trailing dangling markers safely via completeStreamingMarkdown', () => {
    expect(completeStreamingMarkdown('```python\nprint(1)')).toBe('```python\nprint(1)\n```')
    expect(completeStreamingMarkdown('重点是 **未闭合')).toBe('重点是 **未闭合**')
    expect(completeStreamingMarkdown('查看 [招生网](https://yz.chsi.com.cn')).toBe('查看 [招生网](https://yz.chsi.com.cn)')
  })

  it('sanitizes copied table cells (skips citation badges, restores ASCII minus, guards formulas)', () => {
    const fakeCell = {
      getAttribute: () => null,
      cloneNode: () => ({
        querySelectorAll: () => [{ remove: () => {} }],
        textContent: '\u221212.5',
      }),
    }
    expect(cleanCopyCellText(fakeCell)).toBe('-12.5')
    const formulaCell = {
      getAttribute: () => '=SUM(A1:A2)',
    }
    expect(cleanCopyCellText(formulaCell)).toBe("'=SUM(A1:A2)")
  })
})
