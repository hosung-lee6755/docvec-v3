import { useState } from 'react'
import type { FormEvent } from 'react'
import { Loader2, UserPlus } from 'lucide-react'
import type { Person } from '../../hooks/useUsers'
import { describeError } from '../../lib/apiError'
import { Alert, Button, Select } from '../ui'
import { PersonPicker } from './PersonPicker'

export type InviteRole = 'viewer' | 'editor'

const ROLE_LABELS: Record<InviteRole, string> = { viewer: '조회자', editor: '편집자' }

type Props = {
  /** 이미 멤버인 사람의 id. 찾기 목록에서 고를 수 없게 한다 */
  memberIds: ReadonlySet<string>
  onInvite: (email: string, role: InviteRole) => Promise<unknown>
  isPending: boolean
}

/** 프로젝트와 컬렉션이 함께 쓰는 초대 양식. 사람을 찾아 고른 뒤 권한을 정해 초대한다. */
export function InviteMemberForm({ memberIds, onInvite, isPending }: Props) {
  const [person, setPerson] = useState<Person | null>(null)
  const [role, setRole] = useState<InviteRole>('viewer')
  const [error, setError] = useState<string | null>(null)
  const [success, setSuccess] = useState<string | null>(null)

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    if (!person) return
    setError(null)
    setSuccess(null)
    try {
      await onInvite(person.email, role)
      setSuccess(`${person.username}(${person.email})님을 ${ROLE_LABELS[role]}로 초대했습니다.`)
      setPerson(null)
      setRole('viewer')
    } catch (err) {
      setError(describeError(err, '초대하지 못했습니다.'))
    }
  }

  const handleChange = (next: Person | null) => {
    setPerson(next)
    setError(null)
    if (next) setSuccess(null)
  }

  return (
    <form onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-2)' }}>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 'var(--space-2)', alignItems: 'flex-start' }}>
        <PersonPicker value={person} onChange={handleChange} memberIds={memberIds} disabled={isPending} />
        <Select
          aria-label="초대할 권한"
          style={{ flex: '0 0 128px', width: 128 }}
          value={role}
          onChange={(e) => setRole(e.target.value as InviteRole)}
        >
          <option value="viewer">{ROLE_LABELS.viewer}</option>
          <option value="editor">{ROLE_LABELS.editor}</option>
        </Select>
        <Button
          type="submit"
          variant="primary"
          size="sm"
          disabled={isPending || !person}
          icon={isPending
            ? <Loader2 size={14} aria-hidden="true" style={{ animation: 'spin 1s linear infinite' }} />
            : <UserPlus size={14} aria-hidden="true" />}
        >
          초대
        </Button>
      </div>
      <p style={{ margin: 0, fontSize: 'var(--text-xs)', color: 'var(--color-text-muted)', lineHeight: 1.6 }}>
        이름, 이메일, 소속으로 찾은 뒤 목록에서 소속과 이메일을 확인하고 고르세요.
      </p>
      {error && <Alert tone="danger">{error}</Alert>}
      {success && <Alert tone="success">{success}</Alert>}
    </form>
  )
}
