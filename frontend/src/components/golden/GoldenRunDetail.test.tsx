import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import GoldenRunDetail from './GoldenRunDetail'
import type { GoldenEvalRun } from '../../hooks/useGoldenQueries'

function makeRun(over: Partial<GoldenEvalRun> = {}): GoldenEvalRun {
  return {
    id: 'r-1', collection_id: 'c-1', top_k: 5, status: 'DONE', trigger: 'manual',
    mean_precision: 1, mean_recall: 1, mean_hit_rate: 1, mean_mrr: 1,
    with_answers: true, mean_fact_recall: 1, mean_abstain_rate: null, mean_faithfulness: 0.5,
    is_baseline: false, is_regression: null, regression: null, search_settings: null, error_message: null,
    created_at: '2026-12-17T00:00:00Z',
    results: [{
      golden_query_id: 'q-1', query: '지원 한도는?', expected_document_ids: [], retrieved_document_ids: [],
      precision: 1, recall: 1, hit: true, reciprocal_rank: 1, first_hit_rank: 1,
      expected_facts: ['5억'], facts_found: ['5억'], fact_recall: 1, answer_status: 'DONE',
      faithfulness: 0.5, unsupported_numbers: ['9'], answer: '한도는 5억 원, 기간은 9년입니다.',
    }],
    ...over,
  } as GoldenEvalRun
}

describe('GoldenRunDetail 충실도', () => {
  it('shows the run-level 근거 수치 일치율 when answers were evaluated', () => {
    render(<GoldenRunDetail run={makeRun()} filenameFor={() => ''} />)

    expect(screen.getByText('근거 수치 일치율(답변)')).toBeInTheDocument()
    expect(screen.getByText('50.0%')).toBeInTheDocument()
  })

  it('lists the numbers in the answer that the cited sources do not contain', () => {
    render(<GoldenRunDetail run={makeRun()} filenameFor={() => ''} />)

    expect(screen.getByText('근거에 없는 수치: 9')).toBeInTheDocument()
  })

  it('hides the metric for runs that did not evaluate answers', () => {
    render(<GoldenRunDetail run={makeRun({ with_answers: false })} filenameFor={() => ''} />)

    expect(screen.queryByText('근거 수치 일치율(답변)')).not.toBeInTheDocument()
  })

  it('shows a dash instead of 0% when no answer had numbers to check', () => {
    render(<GoldenRunDetail run={makeRun({ mean_faithfulness: null })} filenameFor={() => ''} />)

    const label = screen.getByText('근거 수치 일치율(답변)')
    expect(label.closest('.ds-stat')).toHaveTextContent('-')
  })
})
