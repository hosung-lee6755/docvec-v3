import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import Layout, { SIDEBAR_COLLAPSED_KEY } from './Layout'

vi.mock('../hooks/useDocuments', () => ({
  useWaitingReviewCount: () => 0,
  useFailedCount: () => 0,
}))
vi.mock('../hooks/useInquiries', () => ({
  useOpenInquiryCount: () => ({ data: { total: 0 } }),
}))
vi.mock('../hooks/usePiiReveal', () => ({
  usePiiRevealRequests: () => ({ data: { items: [], pending_count: 0 } }),
}))
vi.mock('./NotificationBell', () => ({ NotificationBell: () => null }))
vi.mock('./CommandPalette', () => ({ CommandPalette: () => null }))
vi.mock('../store/authStore', () => ({
  useAuthStore: (select: (s: unknown) => unknown) =>
    select({ user: { email: 'user@example.com', role: 'viewer' }, clearAuth: vi.fn() }),
}))

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route element={<Layout />}>
          <Route path="/" element={<p>홈 화면</p>} />
          <Route path="/documents" element={<p>문서 화면</p>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  )
}

describe('Layout', () => {
  beforeEach(() => {
    window.localStorage.clear()
  })

  it('goes home when the logo and name are clicked', () => {
    renderAt('/documents')
    expect(screen.getByText('문서 화면')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('link', { name: 'DocVec 홈으로' }))

    expect(screen.getByText('홈 화면')).toBeInTheDocument()
  })

  it('collapses the menu, keeps labels for screen readers, and remembers the choice', () => {
    const { container, unmount } = renderAt('/')
    const shell = container.querySelector('.ds-shell')
    expect(shell).not.toHaveClass('is-collapsed')

    fireEvent.click(screen.getByRole('button', { name: '메뉴 접기' }))

    expect(shell).toHaveClass('is-collapsed')
    expect(screen.getByRole('button', { name: '메뉴 펼치기' })).toHaveAttribute('aria-expanded', 'false')
    expect(screen.getByRole('link', { name: '대시보드' })).toHaveAttribute('title', '대시보드')
    expect(window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY)).toBe('1')

    unmount()
    const again = renderAt('/')
    expect(again.container.querySelector('.ds-shell')).toHaveClass('is-collapsed')
  })

  it('expands again and drops the hover titles', () => {
    window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, '1')
    renderAt('/')

    fireEvent.click(screen.getByRole('button', { name: '메뉴 펼치기' }))

    expect(screen.getByRole('link', { name: '대시보드' })).not.toHaveAttribute('title')
    expect(window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY)).toBe('0')
  })
})
