import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { CollectionShareModal } from './CollectionShareModal'
import type { Collection } from '../../hooks/useCollections'

const idle = { mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false, isError: false, error: null }

vi.mock('../../hooks/useCollections', () => ({
  useCollectionMembers: () => ({ data: { items: [] }, isLoading: false }),
  useInviteMember: () => idle,
  useRemoveMember: () => idle,
  useUpdateCollection: () => idle,
}))
vi.mock('../members/InviteMemberForm', () => ({ InviteMemberForm: () => <div>초대 양식</div> }))

const collection = (extra: Partial<Collection>) => ({
  id: 'c-1', name: 'test', project_id: null, project_name: null, restrict_to_members: false, ...extra,
}) as Collection

function renderModal(c: Collection, onClose = vi.fn()) {
  render(<MemoryRouter><CollectionShareModal collection={c} onClose={onClose} /></MemoryRouter>)
  return onClose
}

describe('CollectionShareModal', () => {
  it('warns that a project collection is shared alone and links to the project members screen', () => {
    const onClose = renderModal(collection({ project_id: 'p-1', project_name: 'hs_test' }))

    expect(screen.getByText(/이 창은 컬렉션 'test'만 공유합니다/)).toHaveTextContent("프로젝트 'hs_test'가 보이지 않고")
    const link = screen.getByRole('link', { name: '프로젝트 멤버 화면으로 가기' })
    expect(link).toHaveAttribute('href', '/projects/p-1/members')

    fireEvent.click(link)
    expect(onClose).toHaveBeenCalled()
  })

  it('shows no project notice for a personal collection', () => {
    renderModal(collection({}))

    expect(screen.queryByRole('link', { name: '프로젝트 멤버 화면으로 가기' })).not.toBeInTheDocument()
    expect(screen.getByRole('heading', { name: '이 컬렉션에 초대' })).toBeInTheDocument()
  })
})
