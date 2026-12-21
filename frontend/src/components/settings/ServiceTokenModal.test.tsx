import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import ServiceTokenModal from './ServiceTokenModal'

const createMutateAsync = vi.fn()
let isPending = false

vi.mock('../../hooks/useAccessTokens', () => ({
  useCreateServiceToken: () => ({ mutateAsync: createMutateAsync, isPending, isError: false, error: null, reset: vi.fn() }),
}))

vi.mock('../../hooks/useCollections', () => ({
  useCollections: () => ({
    data: { items: [{ id: 'c-1', name: '계약 문서' }, { id: 'c-2', name: '인사 규정' }] },
    isLoading: false,
  }),
}))

function renderModal(onClose = vi.fn()) {
  render(<ServiceTokenModal isOpen onClose={onClose} />)
  return onClose
}

describe('ServiceTokenModal', () => {
  beforeEach(() => {
    createMutateAsync.mockReset()
    isPending = false
  })

  it('cannot issue until a name and at least one collection are chosen', () => {
    renderModal()
    const issue = screen.getByRole('button', { name: '발급' })
    expect(issue).toBeDisabled()

    fireEvent.change(screen.getByLabelText('토큰 이름'), { target: { value: 'EviCase 연동' } })
    expect(issue).toBeDisabled()

    fireEvent.click(screen.getByRole('checkbox', { name: '계약 문서' }))
    expect(issue).toBeEnabled()
  })

  it('sends only the chosen collections and the expiry the admin typed', async () => {
    createMutateAsync.mockResolvedValue({ token: 'dvp_secret_once', name: 'EviCase 연동' })
    renderModal()

    fireEvent.change(screen.getByLabelText('토큰 이름'), { target: { value: ' EviCase 연동 ' } })
    fireEvent.change(screen.getByLabelText('유효 기간(일)'), { target: { value: '90' } })
    fireEvent.click(screen.getByRole('checkbox', { name: '인사 규정' }))
    fireEvent.click(screen.getByRole('button', { name: '발급' }))

    await waitFor(() => expect(createMutateAsync).toHaveBeenCalledWith({
      name: 'EviCase 연동', expires_in_days: 90, collection_ids: ['c-2'], scopes: [],
    }))
  })

  it('sends the users:status scope only when the admin grants it', async () => {
    createMutateAsync.mockResolvedValue({ token: 'dvp_secret_once', name: 'EviCase 연동' })
    renderModal()

    fireEvent.change(screen.getByLabelText('토큰 이름'), { target: { value: 'EviCase 연동' } })
    fireEvent.click(screen.getByRole('checkbox', { name: '계약 문서' }))
    fireEvent.click(screen.getByRole('checkbox', { name: /사용자 계정 상태 조회/ }))
    fireEvent.click(screen.getByRole('button', { name: '발급' }))

    await waitFor(() => expect(createMutateAsync).toHaveBeenCalledWith({
      name: 'EviCase 연동', expires_in_days: 90, collection_ids: ['c-1'], scopes: ['users:status'],
    }))
  })

  it('shows the raw token once, with a warning that it cannot be seen again', async () => {
    createMutateAsync.mockResolvedValue({ token: 'dvp_secret_once', name: 'EviCase 연동' })
    renderModal()

    fireEvent.change(screen.getByLabelText('토큰 이름'), { target: { value: 'EviCase 연동' } })
    fireEvent.click(screen.getByRole('checkbox', { name: '계약 문서' }))
    fireEvent.click(screen.getByRole('button', { name: '발급' }))

    expect(await screen.findByLabelText('서비스 토큰 원문')).toHaveTextContent('dvp_secret_once')
    expect(screen.getByText(/지금 한 번만 보입니다/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '발급' })).not.toBeInTheDocument()
  })

  async function issueToken(onClose = vi.fn()) {
    createMutateAsync.mockResolvedValue({ token: 'dvp_secret_once', name: 'EviCase 연동' })
    render(<ServiceTokenModal isOpen onClose={onClose} />)
    fireEvent.change(screen.getByLabelText('토큰 이름'), { target: { value: 'EviCase 연동' } })
    fireEvent.click(screen.getByRole('checkbox', { name: '계약 문서' }))
    fireEvent.click(screen.getByRole('button', { name: '발급' }))
    await screen.findByLabelText('서비스 토큰 원문')
    return onClose
  }

  it('asks before Escape or the X button throws the one-time token away', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const onClose = await issueToken()

    fireEvent.keyDown(document, { key: 'Escape' })
    fireEvent.click(screen.getByRole('button', { name: '닫기' }))

    expect(confirmSpy).toHaveBeenCalledTimes(2)
    expect(onClose).not.toHaveBeenCalled()
    expect(screen.getByLabelText('서비스 토큰 원문')).toHaveTextContent('dvp_secret_once')
  })

  it('closes once the admin confirms', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const onClose = await issueToken()

    fireEvent.click(screen.getByRole('button', { name: '닫기' }))

    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('the "전달했습니다, 닫기" button closes without asking again', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm')
    const onClose = await issueToken()

    fireEvent.click(screen.getByRole('button', { name: '전달했습니다, 닫기' }))

    expect(confirmSpy).not.toHaveBeenCalled()
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('explains what a service token can and cannot do', () => {
    renderModal()
    expect(screen.getByText(/읽기 전용/)).toBeInTheDocument()
    expect(screen.getByText(/질문 답변\(ask\)은 쓸 수 없습니다/)).toBeInTheDocument()
  })
})
