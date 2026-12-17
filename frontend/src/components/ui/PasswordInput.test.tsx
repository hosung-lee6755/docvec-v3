import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { PasswordInput } from './PasswordInput'

describe('PasswordInput', () => {
  it('hides the password until the user asks to see it, then hides it again', () => {
    render(<PasswordInput aria-label="비밀번호" defaultValue="s3cret!" />)
    const input = screen.getByLabelText('비밀번호')
    expect(input).toHaveAttribute('type', 'password')

    fireEvent.click(screen.getByRole('button', { name: '비밀번호 보기' }))
    expect(input).toHaveAttribute('type', 'text')
    expect(screen.getByRole('button', { name: '비밀번호 숨기기' })).toHaveAttribute('aria-pressed', 'true')

    fireEvent.click(screen.getByRole('button', { name: '비밀번호 숨기기' }))
    expect(input).toHaveAttribute('type', 'password')
  })

  it('does not submit the form when the toggle is pressed', () => {
    const onSubmit = vi.fn((e: React.FormEvent) => e.preventDefault())
    render(<form onSubmit={onSubmit}><PasswordInput aria-label="비밀번호" /></form>)

    fireEvent.click(screen.getByRole('button', { name: '비밀번호 보기' }))

    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('disables the toggle together with the input', () => {
    render(<PasswordInput aria-label="비밀번호" disabled />)

    expect(screen.getByLabelText('비밀번호')).toBeDisabled()
    expect(screen.getByRole('button', { name: '비밀번호 보기' })).toBeDisabled()
  })
})
