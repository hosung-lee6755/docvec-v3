import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { InviteMemberForm } from './InviteMemberForm'
import type { Person } from '../../hooks/useUsers'

const kim: Person = { id: 'u-kim', username: '김민수', email: 'minsu@corp.local', department: '재무팀', groups: ['결산TF'] }
const kim2: Person = { id: 'u-kim2', username: '김민수', email: 'minsu2@corp.local', department: '영업팀', groups: [] }
const lee: Person = { id: 'u-lee', username: '이영희', email: 'younghee@corp.local', department: null, groups: [] }

let searchState: { data?: Person[]; isFetching: boolean; isError: boolean } = { data: [], isFetching: false, isError: false }

vi.mock('../../hooks/useUsers', () => ({
  PEOPLE_SEARCH_MIN_LENGTH: 2,
  usePeopleSearch: () => searchState,
}))

function typeQuery(text: string) {
  const box = screen.getByRole('combobox', { name: '초대할 사람 찾기' })
  fireEvent.focus(box)
  fireEvent.change(box, { target: { value: text } })
  act(() => { vi.advanceTimersByTime(300) })
  return box
}

describe('InviteMemberForm', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    searchState = { data: [kim, kim2, lee], isFetching: false, isError: false }
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('shows department, groups and email so people with the same name can be told apart', () => {
    render(<InviteMemberForm memberIds={new Set()} onInvite={vi.fn()} isPending={false} />)

    typeQuery('김민수')

    expect(screen.getByText('재무팀, 결산TF · minsu@corp.local')).toBeInTheDocument()
    expect(screen.getByText('영업팀 · minsu2@corp.local')).toBeInTheDocument()
    expect(screen.getByText('소속 정보 없음 · younghee@corp.local')).toBeInTheDocument()
  })

  it('waits until two characters before searching', () => {
    searchState = { data: undefined, isFetching: false, isError: false }
    render(<InviteMemberForm memberIds={new Set()} onInvite={vi.fn()} isPending={false} />)

    typeQuery('김')

    expect(screen.getByText('2자 이상 입력하면 찾습니다.')).toBeInTheDocument()
    expect(within(screen.getByRole('listbox', { name: '찾은 사람' })).queryByRole('option')).not.toBeInTheDocument()
  })

  it('invites the chosen person by the email from the directory, never by typed text', async () => {
    const onInvite = vi.fn().mockResolvedValue(undefined)
    render(<InviteMemberForm memberIds={new Set()} onInvite={onInvite} isPending={false} />)
    const invite = screen.getByRole('button', { name: '초대' })
    expect(invite).toBeDisabled()

    typeQuery('김민수')
    fireEvent.click(screen.getByText('영업팀 · minsu2@corp.local'))
    fireEvent.change(screen.getByRole('combobox', { name: '초대할 권한' }), { target: { value: 'editor' } })
    await act(async () => { fireEvent.click(invite) })

    expect(onInvite).toHaveBeenCalledWith('minsu2@corp.local', 'editor')
    expect(screen.getByText('김민수(minsu2@corp.local)님을 편집자로 초대했습니다.')).toBeInTheDocument()
  })

  it('picks with the keyboard and lets the user undo the choice', () => {
    render(<InviteMemberForm memberIds={new Set()} onInvite={vi.fn()} isPending={false} />)
    const box = typeQuery('김민수')

    fireEvent.keyDown(box, { key: 'ArrowDown' })
    fireEvent.keyDown(box, { key: 'Enter' })

    expect(screen.queryByRole('combobox', { name: '초대할 사람 찾기' })).not.toBeInTheDocument()
    expect(screen.getByText('영업팀 · minsu2@corp.local')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '김민수 선택 취소' }))
    expect(screen.getByRole('combobox', { name: '초대할 사람 찾기' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '초대' })).toBeDisabled()
  })

  it('does not let existing members be chosen again', () => {
    render(<InviteMemberForm memberIds={new Set(['u-kim'])} onInvite={vi.fn()} isPending={false} />)

    typeQuery('김민수')
    const member = screen.getByText('재무팀, 결산TF · minsu@corp.local').closest('[role="option"]') as HTMLElement
    fireEvent.click(member)

    expect(member).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByText('이미 멤버입니다')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '초대' })).toBeDisabled()
  })

  it('says so when nobody matches', () => {
    searchState = { data: [], isFetching: false, isError: false }
    render(<InviteMemberForm memberIds={new Set()} onInvite={vi.fn()} isPending={false} />)

    typeQuery('없는사람')

    expect(screen.getByText('찾는 사람이 없습니다. 이름이나 이메일을 다시 확인하세요.')).toBeInTheDocument()
  })

  it('shows why an invitation failed and keeps the chosen person', async () => {
    const onInvite = vi.fn().mockRejectedValue(new Error('이미 멤버입니다'))
    render(<InviteMemberForm memberIds={new Set()} onInvite={onInvite} isPending={false} />)

    typeQuery('이영희')
    fireEvent.click(screen.getByText('소속 정보 없음 · younghee@corp.local'))
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '초대' })) })

    expect(screen.getByRole('alert')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '이영희 선택 취소' })).toBeInTheDocument()
  })
})
