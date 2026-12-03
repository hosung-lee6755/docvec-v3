import { useState } from 'react'
import { Alert, Button, ErrorText, Field, Textarea } from '../ui'
import { useRequestPiiReveal } from '../../hooks/usePiiReveal'
import type { PiiRevealStatus } from '../../hooks/usePiiReveal'

const REASON_MIN = 5

function formatTime(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString('ko-KR') : ''
}

/**
 * 관리자가 아닌 사용자의 원문 열람 상태와 요청 양식(2026-12-03).
 * 승인 중이면 만료 시각을, 대기 중이면 보낸 사유를, 반려나 회수, 만료 뒤에는 그 사실과 새 요청 양식을 보인다.
 */
export function PiiRevealAccess({ documentId, status }: { documentId: string; status: PiiRevealStatus }) {
  const requestReveal = useRequestPiiReveal()
  const [reason, setReason] = useState('')
  const request = status.request

  if (status.can_reveal && request) {
    return (
      <Alert tone="info">
        관리자 승인으로 {formatTime(request.expires_at)}까지 이 문서의 민감정보 원문을 볼 수 있습니다. 열람 기록은 감사 로그에 남습니다.
      </Alert>
    )
  }

  if (request?.status === 'pending') {
    return (
      <Alert tone="info">
        {formatTime(request.created_at)}에 원문 열람을 요청했습니다. 관리자가 승인하면 이 화면에 원문 보기 단추가 생깁니다.
        <div className="ds-cell-sub">요청 사유: {request.reason}</div>
      </Alert>
    )
  }

  const previous = (() => {
    if (!request) return null
    if (request.status === 'rejected') {
      return `관리자가 지난 요청을 반려했습니다.${request.decision_note ? ` 사유: ${request.decision_note}` : ''}`
    }
    if (request.status === 'revoked') return '관리자가 열람 승인을 회수했습니다.'
    return `열람 기간이 ${formatTime(request.expires_at)}에 끝났습니다.`
  })()

  const trimmed = reason.trim()
  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault()
    if (trimmed.length < REASON_MIN) return
    requestReveal.mutate({ documentId, reason: trimmed }, { onSuccess: () => setReason('') })
  }

  return (
    <form onSubmit={handleSubmit} className="ds-card" style={{ padding: 'var(--space-3)', display: 'flex', flexDirection: 'column', gap: 'var(--space-2)' }}>
      <p style={{ margin: 0, fontSize: 'var(--text-sm)' }}>
        민감정보 원문은 관리자 승인을 받은 뒤에 볼 수 있습니다. 사유를 적어 요청하면 관리자에게 알림이 가고, 승인되면 정해진 시간 동안 볼 수 있습니다.
      </p>
      {previous && <p className="ds-cell-sub" style={{ margin: 0 }}>{previous}</p>}
      <Field label="열람 사유" hint={`${REASON_MIN}자 이상 적어 주세요. 관리자가 이 사유를 보고 결정합니다.`}>
        {(id) => (
          <Textarea
            id={id}
            rows={2}
            maxLength={500}
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="예: 검토 대기 문서의 전화번호가 실제 번호인지 확인해야 합니다"
          />
        )}
      </Field>
      {requestReveal.isError && <ErrorText error={requestReveal.error} message="열람을 요청하지 못했습니다." />}
      <div>
        <Button type="submit" size="sm" variant="secondary" disabled={trimmed.length < REASON_MIN || requestReveal.isPending}>
          {requestReveal.isPending ? '요청 중…' : '원문 열람 요청'}
        </Button>
      </div>
    </form>
  )
}
