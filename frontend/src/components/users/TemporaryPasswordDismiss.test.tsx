import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import type { MockInstance } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import CreateAccountModal from './CreateAccountModal'
import ResetPasswordModal from './ResetPasswordModal'
import ImportAccountsModal from './ImportAccountsModal'

const createMutateAsync = vi.fn()
const resetMutate = vi.fn()
const importMutateAsync = vi.fn()
let resetData: { temporary_password: string } | undefined

vi.mock('../../hooks/useAccounts', () => ({
  useCreateAccount: () => ({ mutateAsync: createMutateAsync, isPending: false, isError: false, error: null, reset: vi.fn() }),
  useResetPassword: () => ({ mutate: resetMutate, data: resetData, isPending: false, isError: false, error: null, reset: vi.fn() }),
  importProblems: () => [],
  useImportAccounts: () => ({ mutateAsync: importMutateAsync, isPending: false, isError: false, error: null, reset: vi.fn() }),
}))

const USER = { id: 'u-1', email: 'kim@example.com' } as never
const CONFIRM_TEXT = '다시 볼 수 없습니다'

describe('임시 비밀번호가 보이는 모달을 닫을 때', () => {
  let confirmSpy: MockInstance<(message?: string) => boolean>

  beforeEach(() => {
    createMutateAsync.mockReset()
    resetMutate.mockReset()
    importMutateAsync.mockReset()
    resetData = undefined
    confirmSpy = vi.spyOn(window, 'confirm')
  })
  afterEach(() => confirmSpy.mockRestore())

  it('계정 만들기: 임시 비밀번호가 보이는 동안 X를 누르면 먼저 묻고, 거절하면 그대로 둔다', async () => {
    confirmSpy.mockReturnValue(false)
    const onClose = vi.fn()
    createMutateAsync.mockResolvedValue({ user: { email: 'kim@example.com' }, temporary_password: 'Tmp-pass-1' })
    render(<CreateAccountModal isOpen onClose={onClose} />)

    fireEvent.change(screen.getByLabelText('이메일(로그인 아이디)'), { target: { value: 'kim@example.com' } })
    fireEvent.click(screen.getByRole('button', { name: '계정 만들기' }))
    await screen.findByText('Tmp-pass-1')

    fireEvent.click(screen.getByRole('button', { name: '닫기' }))

    expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining(CONFIRM_TEXT))
    expect(onClose).not.toHaveBeenCalled()
    expect(screen.getByText('Tmp-pass-1')).toBeInTheDocument()
  })

  it('계정 만들기: 전달했다는 단추는 묻지 않고 닫는다', async () => {
    const onClose = vi.fn()
    createMutateAsync.mockResolvedValue({ user: { email: 'kim@example.com' }, temporary_password: 'Tmp-pass-1' })
    render(<CreateAccountModal isOpen onClose={onClose} />)
    fireEvent.change(screen.getByLabelText('이메일(로그인 아이디)'), { target: { value: 'kim@example.com' } })
    fireEvent.click(screen.getByRole('button', { name: '계정 만들기' }))
    await screen.findByText('Tmp-pass-1')

    fireEvent.click(screen.getByRole('button', { name: '전달했습니다, 닫기' }))
    expect(confirmSpy).not.toHaveBeenCalled()
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('계정 만들기: 비밀번호가 아직 없을 때는 묻지 않고 닫는다', () => {
    const onClose = vi.fn()
    render(<CreateAccountModal isOpen onClose={onClose} />)
    fireEvent.click(screen.getByRole('button', { name: '닫기' }))
    expect(confirmSpy).not.toHaveBeenCalled()
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('비밀번호 초기화: 임시 비밀번호가 보이는 동안 Esc로 닫으려 하면 묻는다', () => {
    confirmSpy.mockReturnValue(false)
    resetData = { temporary_password: 'Reset-pass-2' }
    const onClose = vi.fn()
    render(<ResetPasswordModal user={USER} onClose={onClose} />)

    fireEvent.keyDown(document, { key: 'Escape' })

    expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining(CONFIRM_TEXT))
    expect(onClose).not.toHaveBeenCalled()
  })

  it('비밀번호 초기화: 경고 화면에서는 묻지 않고 닫는다', () => {
    const onClose = vi.fn()
    render(<ResetPasswordModal user={USER} onClose={onClose} />)
    fireEvent.click(screen.getByRole('button', { name: '닫기' }))
    expect(confirmSpy).not.toHaveBeenCalled()
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('CSV 일괄 등록: 결과 표가 보이는 동안 X로 닫으려 하면 묻는다', async () => {
    confirmSpy.mockReturnValue(false)
    const onClose = vi.fn()
    importMutateAsync.mockResolvedValue({
      count: 1,
      created: [{ email: 'a@example.com', username: 'A', groups: [], temporary_password: 'Imp-pass-3' }],
    })
    render(<ImportAccountsModal isOpen onClose={onClose} />)

    const file = new File(['email\na@example.com'], 'accounts.csv', { type: 'text/csv' })
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, { target: { files: [file] } })
    fireEvent.click(screen.getByRole('button', { name: '등록' }))
    await waitFor(() => expect(screen.getByText('Imp-pass-3')).toBeInTheDocument())

    fireEvent.click(screen.getAllByRole('button', { name: '닫기' })[0])

    expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining(CONFIRM_TEXT))
    expect(onClose).not.toHaveBeenCalled()
  })
})
