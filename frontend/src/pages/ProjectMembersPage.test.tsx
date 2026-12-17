import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import ProjectMembersPage from './ProjectMembersPage'

let isOwner = true
const idle = { mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false, isError: false, error: null }

vi.mock('../hooks/useProjects', () => ({
  useProject: () => ({ data: { id: 'p-1', name: 'hs_test', is_owner: isOwner } }),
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
  beforeEach(() => { isOwner = true })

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
})
