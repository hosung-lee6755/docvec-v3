import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import AccessTokensPage from './AccessTokensPage'

let role = 'admin'
const revokeMutate = vi.fn()

vi.mock('../store/authStore', () => ({
  useAuthStore: (select: (s: { user: { role: string } }) => unknown) => select({ user: { role } }),
}))

vi.mock('../components/settings/ServiceTokenModal', () => ({
  default: ({ isOpen }: { isOpen: boolean }) => (isOpen ? <div role="dialog">서비스 토큰 발급 창</div> : null),
}))

const base = {
  token_prefix: 'dvp_AbCd', created_at: '2026-11-10T01:00:00Z', expires_at: '2027-02-08T01:00:00Z',
  last_used_at: null, revoked_at: null, user_id: 'u-1', username: '김직원', email: 'kim@corp.local',
}

vi.mock('../hooks/useAccessTokens', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../hooks/useAccessTokens')>()
  return {
    ...actual,
    useAllAccessTokens: () => ({
      isLoading: false, isError: false,
      data: {
        mcp_enabled: true,
        items: [
          { ...base, id: 't-1', name: '노트북', status: 'active' },
          { ...base, id: 't-2', name: '옛 토큰', status: 'revoked', revoked_at: '2026-11-10T02:00:00Z' },
          { ...base, id: 't-3', name: 'EviCase 연동', status: 'active', kind: 'service', collection_ids: ['c-1', 'c-2'] },
        ],
      },
    }),
    useRevokeAnyAccessToken: () => ({ mutate: revokeMutate, isPending: false, isError: false }),
  }
})

describe('AccessTokensPage', () => {
  beforeEach(() => {
    role = 'admin'
    revokeMutate.mockReset()
  })

  it('lists every token and only offers revoke for active ones', () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    render(<MemoryRouter><AccessTokensPage /></MemoryRouter>)

    expect(screen.getByText('회수됨')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '김직원의 옛 토큰 회수' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '김직원의 노트북 회수' }))
    expect(revokeMutate).toHaveBeenCalledWith('t-1')
  })

  it('tells admins where personal tokens and service tokens are issued', () => {
    render(<MemoryRouter><AccessTokensPage /></MemoryRouter>)
    expect(screen.getByText(/위의 ‘서비스 토큰 발급’에서 만듭니다/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '계정 설정 > 외부 에이전트로 가기' })).toHaveAttribute('href', '/settings?tab=agent')
  })

  it('opens the service token window from the header button', () => {
    render(<MemoryRouter><AccessTokensPage /></MemoryRouter>)
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '서비스 토큰 발급' }))

    expect(screen.getByRole('dialog')).toHaveTextContent('서비스 토큰 발급 창')
  })

  it('marks a service token and shows how many collections it can read', () => {
    render(<MemoryRouter><AccessTokensPage /></MemoryRouter>)
    expect(screen.getByText('서비스 · 컬렉션 2개')).toBeInTheDocument()
    expect(screen.getAllByText(/^서비스 · 컬렉션/)).toHaveLength(1)
  })

  it('is closed to non-admins', () => {
    role = 'viewer'
    render(<MemoryRouter><AccessTokensPage /></MemoryRouter>)
    expect(screen.getByText('관리자만 접근할 수 있습니다.')).toBeInTheDocument()
  })
})
