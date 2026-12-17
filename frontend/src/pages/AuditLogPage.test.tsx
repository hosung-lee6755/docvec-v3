import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import AuditLogPage from './AuditLogPage'

const filtersSeen = vi.fn()
const downloadCsv = vi.fn()

vi.mock('../store/authStore', () => ({
  useAuthStore: (select: (s: { user: { role: string } }) => unknown) => select({ user: { role: 'admin' } }),
}))

const row = (extra: Record<string, unknown>) => ({
  id: 'a-1', user_id: null, username: null, email: null, action: 'auth.login', resource_type: 'user',
  resource_id: null, detail: null, ip_address: '10.0.0.5', created_at: '2026-12-17T05:00:00Z', ...extra,
})

vi.mock('../hooks/useAudit', () => ({
  useAuditLogs: (filters: unknown) => {
    filtersSeen(filters)
    return {
      isLoading: false, isError: false, refetch: vi.fn(),
      data: {
        total: 2,
        items: [
          row({ id: 'a-1', user_id: 'u-1', username: '홍길동', email: 'hong@corp.local', detail: { status: 'success', rows: 3 } }),
          row({ id: 'a-2', action: 'auth.login_failed' }),
        ],
      },
    }
  },
  downloadAuditLogsCsv: (filters: unknown) => downloadCsv(filters),
}))

const lastFilters = () => filtersSeen.mock.calls[filtersSeen.mock.calls.length - 1][0] as Record<string, unknown>

describe('AuditLogPage', () => {
  beforeEach(() => {
    filtersSeen.mockReset()
    downloadCsv.mockReset()
  })

  it('shows who did each thing, and says so when the actor is unknown', () => {
    render(<AuditLogPage />)

    expect(screen.getByText('홍길동')).toBeInTheDocument()
    expect(screen.getByText('hong@corp.local')).toBeInTheDocument()
    // 로그인 실패는 사용자를 알 수 없다
    expect(screen.getByText('알 수 없음')).toBeInTheDocument()
  })

  it('shows the detail as readable text instead of raw JSON', () => {
    render(<AuditLogPage />)

    expect(screen.getByText('status: success · rows: 3')).toBeInTheDocument()
  })

  it('hides the 30-minute connector sync records by default so real events are not buried', () => {
    render(<AuditLogPage />)

    expect(lastFilters().exclude_action).toEqual(['connector.sync'])
    fireEvent.click(screen.getByRole('checkbox', { name: '원천 동기화 기록 숨기기' }))
    expect(lastFilters().exclude_action).toBeUndefined()
  })

  it('narrows by the day range the admin picks, covering the whole last day', () => {
    render(<AuditLogPage />)

    fireEvent.change(screen.getByLabelText('시작일'), { target: { value: '2026-12-01' } })
    fireEvent.change(screen.getByLabelText('종료일'), { target: { value: '2026-12-17' } })

    expect(lastFilters().from_date).toBe(new Date('2026-12-01T00:00:00').toISOString())
    expect(lastFilters().to_date).toBe(new Date('2026-12-17T23:59:59.999').toISOString())
  })

  it('does not hide the very action the admin asked to see', () => {
    render(<AuditLogPage />)
    expect(lastFilters().exclude_action).toEqual(['connector.sync'])

    // 숨기기와 같은 액션을 고르면 항상 빈 결과가 되므로, 그때는 숨기기를 적용하지 않는다
    fireEvent.change(screen.getByLabelText('액션 거르기'), { target: { value: 'connector.sync' } })

    expect(lastFilters().action).toBe('connector.sync')
    expect(lastFilters().exclude_action).toBeUndefined()
  })

  it('tells the admin when the CSV download fails instead of failing silently', async () => {
    downloadCsv.mockRejectedValue(new Error('network'))
    render(<AuditLogPage />)

    fireEvent.click(screen.getByRole('button', { name: 'CSV 내려받기' }))

    expect(await screen.findByText(/CSV를 내려받지 못했습니다/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'CSV 내려받기' })).toBeEnabled()
  })

  it('downloads the same filtered set, not just the page on screen', () => {
    render(<AuditLogPage />)
    fireEvent.change(screen.getByLabelText('시작일'), { target: { value: '2026-12-01' } })

    fireEvent.click(screen.getByRole('button', { name: 'CSV 내려받기' }))

    const sent = downloadCsv.mock.calls[0][0] as Record<string, unknown>
    expect(sent.exclude_action).toEqual(['connector.sync'])
    expect(sent.from_date).toBe(new Date('2026-12-01T00:00:00').toISOString())
    expect(sent).not.toHaveProperty('limit')
    expect(sent).not.toHaveProperty('offset')
  })
})
