import { useState } from 'react'
import { Link } from 'react-router-dom'
import { EyeOff, ShieldOff } from 'lucide-react'
import {
  Badge, Button, EmptyState, ErrorAlert, ErrorText, Field, Modal, Page, PageBody, PageHeader, Segmented, Spinner,
  Stat, StatStrip, Textarea, Toolbar,
} from '../components/ui'
import type { BadgeTone } from '../components/ui'
import { useDecidePiiReveal, usePiiRevealRequests } from '../hooks/usePiiReveal'
import type { PiiRevealAction, PiiRevealRequest, PiiRevealStatusValue } from '../hooks/usePiiReveal'
import { useAuthStore } from '../store/authStore'

type Filter = PiiRevealStatusValue | 'all'

const FILTER_OPTIONS: { value: Filter; label: string }[] = [
  { value: 'pending', label: '대기' },
  { value: 'approved', label: '승인' },
  { value: 'rejected', label: '반려' },
  { value: 'revoked', label: '회수' },
  { value: 'all', label: '전체' },
]

const ACTION_TEXT: Record<PiiRevealAction, { title: string; confirm: string }> = {
  approve: { title: '열람 승인', confirm: '승인' },
  reject: { title: '열람 반려', confirm: '반려' },
  revoke: { title: '열람 승인 회수', confirm: '회수' },
}

function formatTime(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString('ko-KR') : '-'
}

function statusView(item: PiiRevealRequest): { label: string; tone: BadgeTone } {
  if (item.status === 'pending') return { label: '대기', tone: 'warning' }
  if (item.status === 'rejected') return { label: '반려', tone: 'neutral' }
  if (item.status === 'revoked') return { label: '회수', tone: 'neutral' }
  return item.is_active ? { label: '열람 중', tone: 'success' } : { label: '만료', tone: 'neutral' }
}

interface PendingDecision {
  item: PiiRevealRequest
  action: PiiRevealAction
}

export default function PiiRevealRequestsPage() {
  const isAdmin = useAuthStore((s) => s.user?.role === 'admin')
  const [filter, setFilter] = useState<Filter>('pending')
  const [decision, setDecision] = useState<PendingDecision | null>(null)
  const [note, setNote] = useState('')
  const { data, isLoading, isError, error, refetch } = usePiiRevealRequests(filter === 'all' ? undefined : filter, isAdmin)
  const decide = useDecidePiiReveal()

  if (!isAdmin) {
    return (
      <Page>
        <EmptyState icon={<ShieldOff size={48} aria-hidden="true" />} title="관리자만 접근할 수 있습니다." />
      </Page>
    )
  }

  const items = data?.items ?? []
  const activeCount = items.filter((item) => item.is_active).length

  const openDecision = (item: PiiRevealRequest, action: PiiRevealAction) => {
    decide.reset()
    setNote('')
    setDecision({ item, action })
  }

  const submitDecision = () => {
    if (!decision) return
    decide.mutate(
      { requestId: decision.item.id, action: decision.action, note },
      { onSuccess: () => setDecision(null) },
    )
  }

  return (
    <Page>
      <PageHeader
        title="민감정보 열람 요청"
        subtitle="관리자가 아닌 사용자가 문서의 민감정보 원문을 보려면 여기서 승인을 받아야 합니다. 승인하면 정해진 시간 동안만 볼 수 있고, 열람 기록은 감사 로그에 남습니다."
      />
      <StatStrip>
        <Stat label="승인 대기" value={data?.pending_count ?? 0} tone={(data?.pending_count ?? 0) > 0 ? 'warning' : 'default'} />
        <Stat label="이 목록에서 열람 중" value={activeCount} />
      </StatStrip>
      <Toolbar label="열람 요청 거르기">
        <Segmented label="상태 선택" options={FILTER_OPTIONS} value={filter} onChange={(value) => setFilter(value as Filter)} />
      </Toolbar>
      <PageBody>
        {isLoading && <Spinner />}
        {isError && <ErrorAlert error={error} message="열람 요청을 불러오지 못했습니다." onRetry={() => refetch()} />}
        {!isLoading && !isError && items.length === 0 && (
          <EmptyState icon={<EyeOff size={48} aria-hidden="true" />} title="해당하는 열람 요청이 없습니다." />
        )}
        {!isLoading && !isError && items.length > 0 && (
          <div className="ds-table-wrap">
            <table className="ds-table ds-table--compact">
              <caption className="sr-only">민감정보 열람 요청 목록</caption>
              <thead>
                <tr>
                  <th scope="col">요청 시각</th>
                  <th scope="col">문서</th>
                  <th scope="col">요청자</th>
                  <th scope="col">사유</th>
                  <th scope="col">상태</th>
                  <th scope="col">처리</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => {
                  const view = statusView(item)
                  return (
                    <tr key={item.id}>
                      <td className="ds-cell-muted" style={{ whiteSpace: 'nowrap' }}>{formatTime(item.created_at)}</td>
                      <td>
                        <Link to={`/documents/${item.document_id}?tab=pii`}>{item.document_name ?? item.document_id}</Link>
                      </td>
                      <td>{item.requester_name ?? '-'}</td>
                      <td style={{ maxWidth: 360, whiteSpace: 'pre-wrap' }}>{item.reason}</td>
                      <td>
                        <Badge tone={view.tone}>{view.label}</Badge>
                        {item.status === 'approved' && (
                          <div className="ds-cell-sub">{item.is_active ? `${formatTime(item.expires_at)}까지` : formatTime(item.expires_at)}</div>
                        )}
                        {item.status !== 'pending' && item.decided_by_name && (
                          <div className="ds-cell-sub">{item.decided_by_name}, {formatTime(item.decided_at)}</div>
                        )}
                        {item.decision_note && <div className="ds-cell-sub">메모: {item.decision_note}</div>}
                      </td>
                      <td style={{ whiteSpace: 'nowrap' }}>
                        {item.status === 'pending' && (
                          <span style={{ display: 'flex', gap: 4 }}>
                            <Button size="sm" variant="secondary" onClick={() => openDecision(item, 'approve')}>승인</Button>
                            <Button size="sm" variant="ghost" onClick={() => openDecision(item, 'reject')}>반려</Button>
                          </span>
                        )}
                        {item.is_active && (
                          <Button size="sm" variant="ghost" onClick={() => openDecision(item, 'revoke')}>회수</Button>
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </PageBody>

      <Modal
        isOpen={decision !== null}
        title={decision ? ACTION_TEXT[decision.action].title : ''}
        onClose={() => setDecision(null)}
        footer={
          <>
            <Button variant="ghost" onClick={() => setDecision(null)}>취소</Button>
            <Button variant="primary" onClick={submitDecision} disabled={decide.isPending}>
              {decide.isPending ? '처리 중…' : decision ? ACTION_TEXT[decision.action].confirm : ''}
            </Button>
          </>
        }
      >
        {decision && (
          <>
            <p style={{ margin: 0 }}>
              {decision.item.requester_name ?? '요청자'}님이 “{decision.item.document_name}” 문서의 민감정보 원문 열람을 요청했습니다.
            </p>
            <p className="ds-cell-sub" style={{ margin: 0 }}>사유: {decision.item.reason}</p>
            {decision.action === 'revoke' ? (
              <p style={{ margin: 0 }}>회수하면 요청자는 바로 원문을 볼 수 없게 됩니다.</p>
            ) : (
              <Field label="메모(선택)" hint="요청자에게 알림으로 함께 전달됩니다.">
                {(id) => <Textarea id={id} rows={2} maxLength={500} value={note} onChange={(e) => setNote(e.target.value)} />}
              </Field>
            )}
            {decide.isError && <ErrorText error={decide.error} message="처리하지 못했습니다." />}
          </>
        )}
      </Modal>
    </Page>
  )
}
