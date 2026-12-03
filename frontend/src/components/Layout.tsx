import { useEffect, useState } from 'react'
// NavLink는 쿼리를 무시하고 aria-current를 스스로 붙이므로 Link에 직접 계산한 값을 준다.
import { Outlet, Link, useLocation } from 'react-router-dom'
import { ChevronsLeft, ChevronsRight, LogOut, Menu, Search, Settings, X } from 'lucide-react'
import { useAuthStore } from '../store/authStore'
import { useWaitingReviewCount, useFailedCount } from '../hooks/useDocuments'
import { useOpenInquiryCount } from '../hooks/useInquiries'
import { usePiiRevealRequests } from '../hooks/usePiiReveal'
import { CountBadge } from './ui'
import { CommandPalette } from './CommandPalette'
import { NotificationBell } from './NotificationBell'
import { HOME_ITEM, isNavItemActive, visibleNavGroups } from './navigation'
import type { NavItem } from './navigation'

function initialOf(email: string | undefined): string {
  return (email ?? '?').trim().charAt(0).toUpperCase() || '?'
}

// 넓은 화면에서 왼쪽 메뉴를 아이콘만 남기고 접은 상태. 다음에 열어도 같은 모양이 되도록 브라우저에 남긴다.
export const SIDEBAR_COLLAPSED_KEY = 'docvec.sidebar-collapsed'

function readCollapsed(): boolean {
  try {
    return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === '1'
  } catch {
    return false
  }
}

function writeCollapsed(isCollapsed: boolean): void {
  try {
    window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, isCollapsed ? '1' : '0')
  } catch {
    // 저장소를 쓸 수 없는 브라우저(사생활 보호 모드 등)에서는 이번 화면에서만 접힌다
  }
}

export default function Layout() {
  const clearAuth = useAuthStore((s) => s.clearAuth)
  const user = useAuthStore((s) => s.user)
  const waitingReviewCount = useWaitingReviewCount()
  const failedCount = useFailedCount()
  const location = useLocation()
  const [isPaletteOpen, setIsPaletteOpen] = useState(false)
  // 좁은 화면(860px 이하)에서만 쓰는 메뉴 펼침 상태. 화면을 옮기면 접는다.
  const [isNavOpen, setIsNavOpen] = useState(false)
  const [isCollapsed, setIsCollapsed] = useState(readCollapsed)
  const isAdmin = user?.role === 'admin'
  const openInquiryCount = useOpenInquiryCount(isAdmin).data?.total ?? 0
  const pendingPiiRevealCount = usePiiRevealRequests('pending', isAdmin).data?.pending_count ?? 0

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        setIsPaletteOpen((open) => !open)
      }
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [])

  useEffect(() => {
    setIsNavOpen(false)
  }, [location.pathname, location.search])

  // 알림 창은 body에 포털로 그려져 .ds-shell 아래에 있지 않다. 접힌 메뉴를 덮지 않게 위치를 잡도록 html에도 표시한다.
  useEffect(() => {
    document.documentElement.classList.toggle('sidebar-collapsed', isCollapsed)
    return () => document.documentElement.classList.remove('sidebar-collapsed')
  }, [isCollapsed])

  const toggleCollapsed = () => {
    const next = !isCollapsed
    setIsCollapsed(next)
    writeCollapsed(next)
  }

  const renderItem = ({ to, icon: Icon, label, badge }: NavItem) => {
    const isActive = isNavItemActive(location.pathname, location.search, to)
    return (
      <Link
        key={to}
        to={to}
        className="ds-nav__item"
        aria-current={isActive ? 'page' : undefined}
        title={isCollapsed ? label : undefined}
      >
        <Icon size={16} aria-hidden="true" />
        <span className="ds-nav__label">{label}</span>
        {badge === 'waitingReview' && <CountBadge count={waitingReviewCount} tone="warning" label="검토 대기" />}
        {badge === 'failed' && <CountBadge count={failedCount} tone="danger" label="실패" />}
        {badge === 'inquiry' && <CountBadge count={openInquiryCount} tone="warning" label="접수 대기 문의" />}
        {badge === 'piiReveal' && <CountBadge count={pendingPiiRevealCount} tone="warning" label="승인 대기 열람 요청" />}
      </Link>
    )
  }

  const isSettingsActive = location.pathname === '/settings'

  return (
    <div className={`ds-shell${isCollapsed ? ' is-collapsed' : ''}`}>
      <nav className="ds-sidebar" aria-label="주 메뉴">
        <div className="ds-sidebar__brand">
          {/* 로고와 이름을 누르면 홈(대시보드)으로 간다 */}
          <Link to={HOME_ITEM.to} className="ds-sidebar__home" aria-label="DocVec 홈으로">
            <span className="ds-sidebar__logo" aria-hidden="true">DV</span>
            <span className="ds-sidebar__product" aria-hidden="true">
              <strong>DocVec</strong>
              <span>문서 지식 플랫폼</span>
            </span>
          </Link>
          <button
            type="button"
            className="ds-icon-btn ds-sidebar__collapse"
            aria-label={isCollapsed ? '메뉴 펼치기' : '메뉴 접기'}
            title={isCollapsed ? '메뉴 펼치기' : '메뉴 접기'}
            aria-expanded={!isCollapsed}
            aria-controls="ds-sidebar-body"
            onClick={toggleCollapsed}
          >
            {isCollapsed ? <ChevronsRight size={16} aria-hidden="true" /> : <ChevronsLeft size={16} aria-hidden="true" />}
          </button>
          <button
            type="button"
            className="ds-icon-btn ds-sidebar__toggle"
            aria-label={isNavOpen ? '메뉴 닫기' : '메뉴 열기'}
            aria-expanded={isNavOpen}
            aria-controls="ds-sidebar-body"
            onClick={() => setIsNavOpen((open) => !open)}
          >
            {isNavOpen ? <X size={16} aria-hidden="true" /> : <Menu size={16} aria-hidden="true" />}
          </button>
        </div>

        <div id="ds-sidebar-body" className={`ds-sidebar__body${isNavOpen ? ' is-open' : ''}`}>
        <button
          type="button"
          className="ds-sidebar__find"
          onClick={() => setIsPaletteOpen(true)}
          aria-label="화면 찾기 (Ctrl K)"
          title={isCollapsed ? '화면 찾기 (Ctrl K)' : undefined}
        >
          <Search size={14} aria-hidden="true" />
          <span className="ds-sidebar__find-label" aria-hidden="true">화면 찾기</span>
          <kbd className="ds-kbd" aria-hidden="true">Ctrl K</kbd>
        </button>

        <div className="ds-nav">{renderItem(HOME_ITEM)}</div>

        {visibleNavGroups(isAdmin).map((group) => (
          <div key={group.section} className="ds-nav" role="group" aria-label={group.section}>
            <div className="ds-nav__section" aria-hidden="true">{group.section}</div>
            {group.items.map(renderItem)}
          </div>
        ))}

        <div className="ds-sidebar__footer">
          <div className="ds-user">
            <span className="ds-avatar" aria-hidden="true">{initialOf(user?.email)}</span>
            <span className="ds-user__name" title={user?.email}>{user?.email}</span>
            <NotificationBell />
            <Link
              to="/settings"
              title="계정 설정"
              aria-label="계정 설정"
              className="ds-icon-btn"
              aria-current={isSettingsActive ? 'page' : undefined}
            >
              <Settings size={15} aria-hidden="true" />
            </Link>
          </div>
          <button
            type="button"
            onClick={clearAuth}
            className="ds-nav__item"
            title={isCollapsed ? '로그아웃' : undefined}
            style={{ border: 0, background: 'transparent', cursor: 'pointer', font: 'inherit' }}
          >
            <LogOut size={16} aria-hidden="true" />
            <span className="ds-nav__label" style={{ textAlign: 'left' }}>로그아웃</span>
          </button>
        </div>
        </div>
      </nav>

      <main className="ds-main">
        <div className="ds-main__frame">
          <Outlet />
        </div>
      </main>

      <CommandPalette isOpen={isPaletteOpen} isAdmin={isAdmin} onClose={() => setIsPaletteOpen(false)} />
    </div>
  )
}
