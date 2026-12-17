import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import ProjectMembersPage from './ProjectMembersPage'

let isOwner = true
let projectState: 'ready' | 'loading' | 'error' = 'ready'
const refetchProject = vi.fn()
const idle = { mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false, isError: false, error: null }

vi.mock('../hooks/useProjects', () => ({
  useProject: () => ({
    data: projectState === 'ready' ? { id: 'p-1', name: 'hs_test', is_owner: isOwner } : undefined,
    isLoading: projectState === 'loading',
    isError: projectState === 'error',
    error: projectState === 'error' ? new Error('boom') : null,
    refetch: refetchProject,
  }),
  useProjectMembers: () => ({
    data: { items: [
      { user_id: 'u-1', email: 'owner@corp.local', username: '소유자님', department: '기획팀', role: 'owner', created_at: null },
      { user_id: 'u-2', email: 'member@corp.local', username: '멤버님', department: null, role: 'editor', created_at: null },
    ] },
    isLoading: false, isError: false, error: null, refetch: vi.fn(),
  }),
  useInviteProjectMember: () => idle,
  useRemoveProjectMember: () => idle,
}))
vi.mock('../components/members/InviteMemberForm', () => ({ InviteMemberForm: () => <div>초대 양식</div> }))

function renderPage() {
  render(
    <MemoryRouter initialEntries={['/projects/p-1/members']}>
      <Routes><Route path="/projects/:projectId/members" element={<ProjectMembersPage />} /></Routes>
    </MemoryRouter>,
  )
}

describe('ProjectMembersPage', () => {
  beforeEach(() => { isOwner = true; projectState = 'ready'; refetchProject.mockReset() })

  it('lets the owner invite and explains that collection sharing is narrower', () => {
    renderPage()

    expect(screen.getByRole('heading', { name: '멤버' })).toBeInTheDocument()
    expect(screen.getByText('초대 양식')).toBeInTheDocument()
    expect(screen.getByText(/"공유" 단추는 그 컬렉션 하나만 공유하므로/)).toBeInTheDocument()
    expect(screen.getByText('기획팀 · owner@corp.local')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '멤버님 멤버 제거' })).toBeInTheDocument()
  })

  it('shows members read-only to people who do not own the project', () => {
    isOwner = false
    renderPage()

    expect(screen.queryByText('초대 양식')).not.toBeInTheDocument()
    expect(screen.getByText('멤버 초대와 제거는 프로젝트 소유자만 할 수 있습니다.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '멤버님 멤버 제거' })).not.toBeInTheDocument()
  })

  it('프로젝트를 불러오는 동안에는 빈 화면 대신 불러오는 중임을 보여 준다', () => {
    projectState = 'loading'
    renderPage()

    expect(screen.getByRole('status')).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: '멤버' })).not.toBeInTheDocument()
  })

  it('프로젝트를 불러오지 못하면 원인을 알리고 다시 시도할 수 있다', () => {
    projectState = 'error'
    renderPage()

    expect(screen.getByText('프로젝트 정보를 불러오지 못했습니다.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /다시 시도/ }))
    expect(refetchProject).toHaveBeenCalledTimes(1)
  })
})
