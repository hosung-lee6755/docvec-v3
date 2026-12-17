import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { DepartmentCell } from './DepartmentCell'
import type { User } from '../../hooks/useUsers'

const base: User = {
  id: 'u-1', email: 'kim@corp.local', username: '김직원', role: 'viewer', is_active: true,
  clearance_level: 'Internal', auth_source: 'local', department: '영업팀', created_at: '2026-12-03T00:00:00Z',
}

describe('DepartmentCell', () => {
  it('saves a changed department when the field loses focus', () => {
    const onSave = vi.fn()
    render(<DepartmentCell user={base} isLocked={false} isSaving={false} onSave={onSave} />)
    const field = screen.getByLabelText('kim@corp.local 소속')

    fireEvent.change(field, { target: { value: '  기획팀 ' } })
    fireEvent.blur(field)

    expect(onSave).toHaveBeenCalledWith('기획팀')
  })

  it('does not save when nothing changed and reverts on Escape', () => {
    const onSave = vi.fn()
    render(<DepartmentCell user={base} isLocked={false} isSaving={false} onSave={onSave} />)
    const field = screen.getByLabelText('kim@corp.local 소속')

    fireEvent.change(field, { target: { value: '기획팀' } })
    fireEvent.keyDown(field, { key: 'Escape' })
    fireEvent.blur(field)

    expect(field).toHaveValue('영업팀')
    expect(onSave).not.toHaveBeenCalled()
  })

  it('shows directory accounts read-only because AD owns their department', () => {
    render(<DepartmentCell user={{ ...base, auth_source: 'ldap' }} isLocked isSaving={false} onSave={vi.fn()} />)

    expect(screen.queryByLabelText('kim@corp.local 소속')).not.toBeInTheDocument()
    expect(screen.getByText('영업팀')).toHaveAttribute('title', '소속은 AD 값을 따릅니다.')
  })
})
