import { useState } from 'react'
import { Loader2 } from 'lucide-react'
import {
  useApprovePii, useBulkReviewPii, usePiiDetections, useRejectPii, useRevealAllPii, useRevealPii,
} from '../../hooks/useDocumentStructure'
import { usePiiRevealStatus } from '../../hooks/usePiiReveal'
import { useAuthStore } from '../../store/authStore'
import { ErrorText } from '../ui'
import { PiiRevealAccess } from './PiiRevealAccess'
import { PII_TYPE_LABELS } from '../../lib/documentQueues'

const PII_ACTION_LABELS: Record<string, string> = {
  MARK: '표시', MASK: '마스킹', TOKENIZE: '토큰화', REMOVE: '제거', EXCLUDE_EMBEDDING: '임베딩 제외',
}

const REFLECTING_NOTICE = '바꾼 결정을 본문과 검색 데이터에 반영하는 중입니다. 끝나면 이 목록이 새로 고쳐지고 다시 결정할 수 있습니다.'
const CELL = { padding: '6px 10px', borderBottom: '1px solid var(--color-surface-muted)' }

export default function PiiDetectionsTab({ documentId }: { documentId: string }) {
  const { data, isLoading, isError, error } = usePiiDetections(documentId)
  const approve = useApprovePii()
  const reject = useRejectPii()
  const reveal = useRevealPii()
  const revealAll = useRevealAllPii()
  const bulkReview = useBulkReviewPii()
  const isAdmin = useAuthStore((s) => s.user?.role === 'admin')
  const revealStatus = usePiiRevealStatus(documentId)
  // 관리자는 언제든, 그 밖의 사용자는 관리자에게 열람을 승인받은 동안만 원문을 본다(2026-12-03)
  const canReveal = isAdmin || revealStatus.data?.can_reveal === true
  const [revealed, setRevealed] = useState<Record<string, string>>({})
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set())

  const handleReveal = (detectionId: string) => {
    if (revealed[detectionId] != null) {
      setRevealed((prev) => {
        const next = { ...prev }
        delete next[detectionId]
        return next
      })
      return
    }
    reveal.mutate({ documentId, detectionId }, {
      onSuccess: (res) => setRevealed((prev) => ({ ...prev, [detectionId]: res.value })),
    })
  }

  // 결정을 바꾸면 열어 둔 원문을 모두 닫는다. 같은 값의 다른 탐지도 함께 바뀌고, 가림이 바뀌면 다시 처리되어
  // 탐지 목록 자체가 새로 만들어지기 때문이다. 예전에는 해제한 뒤에도 연 원문이 그대로 남았다(2026-12-03)
  const hideRevealed = () => setRevealed({})

  const handleRevealAll = () => {
    revealAll.mutate({ documentId }, { onSuccess: (res) => setRevealed(res.values) })
  }

  const afterDecision = () => {
    setSelectedIds(new Set())
    hideRevealed()
  }

  const handleBulkReview = (shouldApprove: boolean) => {
    const message = shouldApprove
      ? '탐지된 값을 모두 실제 민감정보로 보고 조치(마스킹 등)를 적용합니다. 적용 안 함으로 둔 항목도 바뀌며, 가림이 바뀌면 문서를 바로 다시 처리합니다. 계속할까요?'
      : '탐지된 값을 모두 잘못 탐지된 것으로 보고 조치를 적용하지 않습니다. 문서를 바로 다시 처리해 본문과 검색 데이터에 원래 글자를 그대로 둡니다. 계속할까요?'
    if (!window.confirm(message)) return
    bulkReview.mutate({ documentId, approve: shouldApprove }, { onSuccess: afterDecision })
  }

  const handleSelectedReview = (shouldApprove: boolean) => {
    if (selectedIds.size === 0) return
    bulkReview.mutate({ documentId, approve: shouldApprove, detectionIds: [...selectedIds] }, { onSuccess: afterDecision })
  }

  const toggleSelect = (detectionId: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev)
      if (next.has(detectionId)) next.delete(detectionId)
      else next.add(detectionId)
      return next
    })
  }

  if (isError) return <ErrorText error={error} message="민감정보 탐지 결과를 불러오지 못했습니다." />

  if (isLoading) {
    return (
      <div style={{ display: 'flex', justifyContent: 'center', padding: 'var(--space-6)' }}>
        <Loader2 size={20} style={{ animation: 'spin 1s linear infinite', color: 'var(--color-text-muted)' }} />
      </div>
    )
  }

  const detections = data?.detections ?? []
  // 결정은 문서 편집 권한이 있어야 바꿀 수 있다. 권한이 없으면 단추 대신 결과만 보인다(2026-12-03)
  const canDecide = data?.can_decide === true
  const isReflecting = data?.reflecting === true
  if (!detections.length) {
    return (
      <p style={{ color: 'var(--color-text-muted)', fontSize: 13, margin: 0 }}>
        {isReflecting ? REFLECTING_NOTICE : '탐지된 민감정보가 없습니다.'}
      </p>
    )
  }
  const approvedCount = detections.filter((d) => d.approved_by).length
  const rejectedCount = detections.filter((d) => !d.approved_by && d.rejected).length
  const revealedCount = Object.keys(revealed).length
  const isReviewBusy = approve.isPending || reject.isPending || bulkReview.isPending || isReflecting
  const reflectError = [approve.data, reject.data, bulkReview.data].find((r) => r?.reflect_error)?.reflect_error
  // 재처리 등으로 목록이 바뀌면 사라진 탐지는 선택에서 뺀다
  const selectedCount = detections.filter((d) => selectedIds.has(d.id)).length
  const isAllSelected = selectedCount > 0 && selectedCount === detections.length
  const toggleAll = () => setSelectedIds(isAllSelected ? new Set() : new Set(detections.map((d) => d.id)))

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
      {!isAdmin && revealStatus.data && <PiiRevealAccess documentId={documentId} status={revealStatus.data} />}
      {!isAdmin && revealStatus.isError && (
        <ErrorText error={revealStatus.error} message="원문 열람 상태를 불러오지 못했습니다." />
      )}
      {/* '승인/해제'는 원문 열람 승인과 헷갈려서 조치 적용 여부로 이름을 바꿨다(2026-12-03) */}
      <p style={{ fontSize: 12, color: 'var(--color-text-muted)', margin: 0, lineHeight: 1.6 }}>
        <strong>조치 적용</strong>은 실제 민감정보이므로 조치 칸의 처리(마스킹 등)대로 가린다는 결정이고,
        {' '}<strong>적용 안 함</strong>은 잘못 탐지된 값이므로 원래 글자를 그대로 둔다는 결정입니다.
        {' '}같은 값이 여러 곳에서 탐지되었으면 한 곳을 바꿀 때 나머지도 함께 바뀝니다.
        {' '}가림 여부가 바뀌면 이 문서를 민감정보 단계부터 바로 다시 처리해 본문과 검색 데이터에 반영하며,
        {' '}반영하는 동안(문서 크기에 따라 몇 분)에는 결정을 바꿀 수 없습니다.
        {' '}원문 보기는 결정을 내리려고 값을 잠시 확인하는 기능이며, 결정을 바꾸면 열어 둔 원문은 닫힙니다.
        {!canDecide && ' 결정은 이 문서의 편집 권한이 있는 사용자가 합니다.'}
      </p>
      {isReflecting && (
        <p role="status" className="ds-badge ds-badge--warning" style={{ margin: 0, padding: '6px 10px', fontSize: 12, whiteSpace: 'normal' }}>
          {REFLECTING_NOTICE}
        </p>
      )}
      {reflectError && (
        <ErrorText error={new Error(reflectError)} message="결정은 저장했지만 문서에 반영하지 못했습니다." />
      )}
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
        <p style={{ fontSize: 12, color: 'var(--color-text-muted)', margin: 0, marginRight: 'auto' }}>
          탐지 {detections.length}건, 조치 적용 {approvedCount}건, 적용 안 함 {rejectedCount}건
          {selectedCount > 0 && `, 선택 ${selectedCount}건`}
        </p>
        {canDecide && (
          <>
        <button
          type="button"
          onClick={() => handleSelectedReview(true)}
          disabled={isReviewBusy || selectedCount === 0}
          className="ds-btn ds-btn--ghost ds-btn--sm"
        >
          선택 적용
        </button>
        <button
          type="button"
          onClick={() => handleSelectedReview(false)}
          disabled={isReviewBusy || selectedCount === 0}
          className="ds-btn ds-btn--ghost ds-btn--sm"
        >
          선택 적용 안 함
        </button>
        <button
          type="button"
          onClick={() => handleBulkReview(true)}
          disabled={isReviewBusy || approvedCount === detections.length}
          className="ds-btn ds-btn--ghost ds-btn--sm"
        >
          전체 적용
        </button>
        <button
          type="button"
          onClick={() => handleBulkReview(false)}
          disabled={isReviewBusy || rejectedCount === detections.length}
          className="ds-btn ds-btn--ghost ds-btn--sm"
        >
          전체 적용 안 함
        </button>
          </>
        )}
        {canReveal && (
          <>
            <button
              type="button"
              onClick={handleRevealAll}
              disabled={revealAll.isPending}
              className="ds-btn ds-btn--ghost ds-btn--sm"
            >
              {revealAll.isPending ? '여는 중…' : '전체 원문 보기'}
            </button>
            <button
              type="button"
              onClick={() => setRevealed({})}
              disabled={revealedCount === 0}
              className="ds-btn ds-btn--ghost ds-btn--sm"
            >
              전체 숨기기
            </button>
          </>
        )}
      </div>
      {revealAll.isError && <ErrorText error={revealAll.error} message="원문을 한꺼번에 열지 못했습니다." />}
      {bulkReview.isError && <ErrorText error={bulkReview.error} message="일괄 처리하지 못했습니다." />}
      {approve.isError && <ErrorText error={approve.error} message="조치를 적용하지 못했습니다." />}
      {reject.isError && <ErrorText error={reject.error} message="적용 안 함으로 바꾸지 못했습니다." />}
      {reveal.isError && <ErrorText error={reveal.error} message="원문을 보지 못했습니다." />}
      <div style={{ overflowX: 'auto', border: '1px solid var(--color-border)', borderRadius: 'var(--radius-sm)' }}>
        <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
          <thead>
            <tr style={{ background: 'var(--color-surface-subtle)' }}>
              {canDecide && (
                <th style={{ width: 28, padding: '6px 10px', borderBottom: '1px solid var(--color-border)' }}>
                  <input type="checkbox" aria-label="민감정보 전체 선택" checked={isAllSelected} onChange={toggleAll} />
                </th>
              )}
              {[
                '유형', '탐지 값(마스킹)', '위치', '신뢰도', '조치', '조치 적용',
                ...(canReveal ? ['원문'] : []),
              ].map((h) => (
                <th key={h} style={{ textAlign: 'left', padding: '6px 10px', borderBottom: '1px solid var(--color-border)' }}>{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {detections.map((d) => (
              <tr key={d.id}>
                {canDecide && (
                  <td style={CELL}>
                    <input
                      type="checkbox"
                      aria-label={`${PII_TYPE_LABELS[d.entity_type] ?? d.entity_type} ${d.masked_value ?? ''} 선택`}
                      checked={selectedIds.has(d.id)}
                      onChange={() => toggleSelect(d.id)}
                    />
                  </td>
                )}
                <td style={{ padding: '6px 10px', borderBottom: '1px solid var(--color-surface-muted)' }}>{PII_TYPE_LABELS[d.entity_type] ?? d.entity_type}</td>
                <td style={{ padding: '6px 10px', borderBottom: '1px solid var(--color-surface-muted)', fontFamily: 'var(--font-mono)' }}>
                  {d.masked_value ?? '-'}
                </td>
                <td style={{ padding: '6px 10px', borderBottom: '1px solid var(--color-surface-muted)', color: 'var(--color-text-muted)' }}>
                  {d.page_number != null ? `${d.page_number}페이지` : '-'}
                </td>
                <td style={{ padding: '6px 10px', borderBottom: '1px solid var(--color-surface-muted)' }}>
                  {d.confidence != null ? d.confidence.toFixed(2) : '-'}
                </td>
                <td style={{ padding: '6px 10px', borderBottom: '1px solid var(--color-surface-muted)' }}>
                  {PII_ACTION_LABELS[d.action] ?? d.action}
                </td>
                <td style={{ padding: '6px 10px', borderBottom: '1px solid var(--color-surface-muted)' }}>
                  {d.approved_by && <span className="ds-badge ds-badge--success">적용됨</span>}
                  {!d.approved_by && d.rejected && <span className="ds-badge ds-badge--neutral">적용 안 함</span>}
                  {!d.approved_by && !d.rejected && !canDecide && (
                    <span className="ds-badge ds-badge--warning">결정 전</span>
                  )}
                  {!d.approved_by && !d.rejected && canDecide && (
                    <span style={{ display: 'flex', gap: 4 }}>
                      <button
                        type="button"
                        onClick={() => approve.mutate({ documentId, detectionId: d.id }, { onSuccess: hideRevealed })}
                        disabled={isReviewBusy}
                        className="ds-btn ds-btn--ghost ds-btn--sm"
                        style={{ cursor: 'pointer' }}
                      >
                        적용
                      </button>
                      <button
                        type="button"
                        onClick={() => reject.mutate({ documentId, detectionId: d.id }, { onSuccess: hideRevealed })}
                        disabled={isReviewBusy}
                        className="ds-btn ds-btn--ghost ds-btn--sm"
                        style={{ cursor: 'pointer' }}
                      >
                        적용 안 함
                      </button>
                    </span>
                  )}
                </td>
                {canReveal && (
                  <td style={{ padding: '6px 10px', borderBottom: '1px solid var(--color-surface-muted)' }}>
                    <button
                      type="button"
                      onClick={() => handleReveal(d.id)}
                      disabled={reveal.isPending}
                      className="ds-btn ds-btn--ghost ds-btn--sm"
                      style={{ cursor: 'pointer' }}
                    >
                      {revealed[d.id] != null ? '숨기기' : '원문 보기'}
                    </button>
                    {revealed[d.id] != null && (
                      <div style={{ marginTop: 4, fontFamily: 'var(--font-mono)', fontSize: 11, color: 'var(--color-danger)' }}>
                        {revealed[d.id]}
                      </div>
                    )}
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}
