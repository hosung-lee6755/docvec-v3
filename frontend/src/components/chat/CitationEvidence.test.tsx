import { describe, it, expect } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { CitationEvidence, LowOcrBadge, QuoteCheckBadge, QuotedText } from './CitationEvidence'

describe('CitationEvidence', () => {
  it('stays collapsed until the reader opens it, then shows only computed scores', () => {
    render(<CitationEvidence evidence={{ scores: { vector: 0.81, fused: 0.7 }, matched_terms: ['매출', '분기'] }} />)
    const toggle = screen.getByRole('button', { name: /왜 근거가 됐나/ })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByText('의미 유사도')).not.toBeInTheDocument()

    fireEvent.click(toggle)

    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('의미 유사도')).toBeInTheDocument()
    expect(screen.getByText('융합')).toBeInTheDocument()
    // 재순위를 하지 않았으면 그 줄은 없다
    expect(screen.queryByText('재순위')).not.toBeInTheDocument()
    expect(screen.getByText('매출, 분기')).toBeInTheDocument()
  })

  it('renders nothing for masked or empty evidence', () => {
    const { container: masked } = render(<CitationEvidence evidence={null} />)
    expect(masked).toBeEmptyDOMElement()
    const { container: empty } = render(<CitationEvidence evidence={{ scores: {}, matched_terms: [] }} />)
    expect(empty).toBeEmptyDOMElement()
  })

  it('says the match was by meaning only when no terms overlapped', () => {
    render(<CitationEvidence evidence={{ scores: { vector: 0.5 }, matched_terms: [] }} />)
    fireEvent.click(screen.getByRole('button', { name: /왜 근거가 됐나/ }))
    expect(screen.getByText('없음(뜻으로만 찾음)')).toBeInTheDocument()
  })
})

describe('LowOcrBadge', () => {
  it('warns only when the page is below the OCR threshold', () => {
    const { rerender } = render(<LowOcrBadge evidence={{ ocr_confidence: 0.42, low_ocr: true }} />)
    expect(screen.getByText(/OCR 신뢰도 낮음 42%/)).toBeInTheDocument()

    rerender(<LowOcrBadge evidence={{ ocr_confidence: 0.9, low_ocr: false }} />)
    expect(screen.queryByText(/OCR 신뢰도 낮음/)).not.toBeInTheDocument()
  })
})

describe('인용 구절 확인(V1)', () => {
  const text = '직원의 근무시간은 휴게시간을 제외하고 40시간으로 한다.'
  const start = text.indexOf('휴게시간')
  const end = text.indexOf('으로') + 2

  it('marks the checked phrase inside the excerpt', () => {
    render(<p><QuotedText text={text} check={{ status: 'chunk', quote: text.slice(start, end), start, end }} /></p>)

    expect(screen.getByText(text.slice(start, end)).tagName).toBe('MARK')
  })

  it('shows the text as is when the stored range no longer matches', () => {
    const { container } = render(<p><QuotedText text={text} check={{ status: 'chunk', quote: '다른 글', start, end }} /></p>)

    expect(container.querySelector('mark')).toBeNull()
    expect(container.textContent).toBe(text)
  })

  it('labels each status and shows nothing for an uncited excerpt', () => {
    const { rerender, container } = render(<QuoteCheckBadge check={{ status: 'unverified' }} />)
    expect(screen.getByText('구절 확인 안 됨')).toBeInTheDocument()
    rerender(<QuoteCheckBadge check={{ status: 'context' }} />)
    expect(screen.getByText('주변 문맥에서 확인')).toBeInTheDocument()
    rerender(<QuoteCheckBadge check={null} />)
    expect(container).toBeEmptyDOMElement()
  })
})
