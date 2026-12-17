import { useState } from 'react'
import type { KeyboardEvent } from 'react'
import type { User } from '../../hooks/useUsers'
import { Input } from '../ui'

type Props = {
  user: User
  /** AD 계정이나 내부 계정처럼 이 화면에서 고칠 수 없으면 참 */
  isLocked: boolean
  isSaving: boolean
  onSave: (department: string) => void
}

/**
 * 사용자 목록의 소속 칸. 로컬 계정은 고친 뒤 칸을 벗어나거나 Enter를 누르면 저장하고, Esc로 되돌린다.
 * AD 계정의 소속은 AD를 따르므로 글로만 보인다.
 */
export function DepartmentCell({ user, isLocked, isSaving, onSave }: Props) {
  const saved = user.department ?? ''
  const [draft, setDraft] = useState(saved)
  const [lastSaved, setLastSaved] = useState(saved)
  // 목록을 다시 읽어 저장된 값이 바뀌면 입력 칸도 맞춘다(렌더 중 파생)
  if (saved !== lastSaved) {
    setLastSaved(saved)
    setDraft(saved)
  }

  if (isLocked) {
    return (
      <span className="ds-cell-muted" title={user.auth_source === 'ldap' ? '소속은 AD 값을 따릅니다.' : undefined}>
        {saved || '-'}
      </span>
    )
  }

  const commit = () => {
    const next = draft.trim()
    if (next !== saved) onSave(next)
  }

  const handleKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter') {
      e.preventDefault()
      e.currentTarget.blur()
    } else if (e.key === 'Escape') {
      setDraft(saved)
    }
  }

  return (
    <Input
      controlSize="sm"
      aria-label={`${user.email} 소속`}
      value={draft}
      maxLength={255}
      placeholder="소속 입력"
      disabled={isSaving}
      style={{ minWidth: 120 }}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={commit}
      onKeyDown={handleKeyDown}
    />
  )
}
