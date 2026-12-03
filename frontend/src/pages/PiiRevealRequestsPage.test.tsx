import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import PiiRevealRequestsPage from './PiiRevealRequestsPage'

let role = 'admin'
let items: Record<string, unknown>[] = []
const decideMutate = vi.fn()
const listCalls: (string | undefined)[] = []

vi.mock('../store/authStore', () => ({
  useAuthStore: (select: (s: { user: { role: string } }) => unknown) => select({ user: { role } }),
}))

vi.mock('../hooks/usePiiReveal', () => ({
  usePiiRevealRequests: (status: string | undefined) => {
    listCalls.push(status)
    return { data: { items, pending_count: items.filter((i) => i.status === 'pending').length }, isLoading: false, isError: false }
  },
  useDecidePiiReveal: () => ({ mutate: decideMutate, reset: vi.fn(), isPending: false, isError: false }),
}))

const request = (id: string, extra: Record<string, unknown> = {}) => ({
  id, document_id: `doc-${id}`, document_name: '인사기록.pdf', requester_id: 'u-1', requester_name: 'viewer1',
  reason: '연락처 확인이 필요합니다', status: 'pending', decided_by_name: null, decided_at: null,
  decision_note: null, expires_at: null, created_at: '2026-12-03T01:00:00Z', is_active: false, ...extra,
})

function renderPage() {
  return render(
    <MemoryRouter>
      <PiiRevealRequestsPage />
    </MemoryRouter>,
  )
}

describe('PiiRevealRequestsPage', () => {
  beforeEach(() => {
    role = 'admin'
    items = [request('r-1')]
    decideMutate.mockReset()
    listCalls.length = 0
  })

  it('lists pending requests first and links to the document PII tab', () => {
    renderPage()

    expect(listCalls[0]).toBe('pending')
    const row = screen.getByRole('row', { name: /인사기록\.pdf/ })
    expect(within(row).getByRole('link', { name: '인사기록.pdf' })).toHaveAttribute('href', '/documents/doc-r-1?tab=pii')
    expect(within(row).getByText('연락처 확인이 필요합니다')).toBeInTheDocument()
  })

  it('approves with an optional note after confirming in the dialog', () => {
    renderPage()

    fireEvent.click(within(screen.getByRole('table')).getByRole('button', { name: '승인' }))
    fireEvent.change(screen.getByLabelText('메모(선택)'), { target: { value: '오늘만 확인하세요' } })
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '승인' }))

    expect(decideMutate).toHaveBeenCalledWith(
      { requestId: 'r-1', action: 'approve', note: '오늘만 확인하세요' }, expect.anything(),
    )
  })

  it('offers revoke only for approvals that are still active', () => {
    items = [
      request('r-active', { status: 'approved', is_active: true, expires_at: '2026-12-04T01:00:00Z' }),
      request('r-expired', { status: 'approved', is_active: false, expires_at: '2026-12-02T01:00:00Z', document_name: '지난문서.pdf' }),
    ]
    renderPage()

    expect(within(screen.getByRole('table')).getAllByRole('button', { name: '회수' })).toHaveLength(1)
    expect(screen.getByText('열람 중')).toBeInTheDocument()
    expect(screen.getByText('만료')).toBeInTheDocument()

    fireEvent.click(within(screen.getByRole('table')).getByRole('button', { name: '회수' }))
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '회수' }))

    expect(decideMutate).toHaveBeenCalledWith({ requestId: 'r-active', action: 'revoke', note: '' }, expect.anything())
  })

  it('blocks non-administrators', () => {
    role = 'viewer'
    renderPage()

    expect(screen.getByText('관리자만 접근할 수 있습니다.')).toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })
})
