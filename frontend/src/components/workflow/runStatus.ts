import type { BadgeTone } from '../ui/classes'

interface RunStatusBadge {
  label: string
  tone: BadgeTone
}

// 실행(run)과 단계(step)가 함께 쓰는 상태. 백엔드가 보내는 값을 빠짐없이 한글로 보인다.
const RUN_STATUS_BADGE: Record<string, RunStatusBadge> = {
  QUEUED: { label: '대기 중', tone: 'neutral' },
  RUNNING: { label: '실행 중', tone: 'info' },
  COMPLETED: { label: '완료', tone: 'success' },
  FAILED: { label: '실패', tone: 'danger' },
  CANCELLED: { label: '취소됨', tone: 'neutral' },
  PENDING: { label: '대기', tone: 'neutral' },
  SKIPPED: { label: '건너뜀', tone: 'neutral' },
  WAITING_REVIEW: { label: '검토 대기', tone: 'warning' },
}

export function runStatusBadge(status: string): RunStatusBadge {
  return RUN_STATUS_BADGE[status] ?? { label: status, tone: 'neutral' }
}
