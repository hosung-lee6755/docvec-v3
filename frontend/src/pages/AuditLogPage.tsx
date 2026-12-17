import { useState } from 'react'
import { Download, ScrollText, ShieldOff } from 'lucide-react'
import { downloadAuditLogsCsv, useAuditLogs } from '../hooks/useAudit'
import type { AuditLogFilters, AuditLogItem } from '../hooks/useAudit'
import { useAuthStore } from '../store/authStore'
import { describeAuditDetail } from '../lib/auditDetail'
import { Alert, Button, EmptyState, ErrorAlert, Input, Page, PageBody, PageHeader, Select, Spinner, Stat, StatStrip, Toolbar } from '../components/ui'

const PAGE_SIZE = 50

const ACTION_LABELS: Record<string, string> = {
  'auth.login': '로그인',
  'auth.login_failed': '로그인 실패',
  'auth.register': '회원가입',
  'document.delete': '문서 삭제',
  'user.update': '사용자 정보 변경',
  'user.delete': '사용자 삭제',
  'api_key.set': 'API 키 등록',
  'api_key.delete': 'API 키 삭제',
  'project.member_invite': '프로젝트 멤버 초대',
  'project.member_remove': '프로젝트 멤버 제거',
  'group.create': '그룹 생성',
  'group.update': '그룹 수정',
  'group.delete': '그룹 삭제',
  'group.member_add': '그룹 멤버 추가',
  'group.member_remove': '그룹 멤버 제거',
  'user.clearance_update': '열람등급 변경',
  'document.security_level_update': '문서 보안등급 변경',
  'document.acl_update': '문서 접근 허용 변경',
  'collection.security_level_update': '컬렉션 기본 등급 변경',
  'document.preview': '원문 미리보기',
  'document.download': '원문 다운로드',
  'collection.export': '컬렉션 내보내기',
  'answer_trace.view': '답변 추적 열람',
  'governance.report_download': 'AI 기본법 근거 자료 내려받기',
  'connector.create': '원천 연결 추가',
  'connector.update': '원천 연결 수정',
  'connector.delete': '원천 연결 삭제',
  'connector.sync_request': '원천 동기화 요청',
  'connector.sync': '원천 동기화 실행',
  'directory.sync': 'AD 동기화',
  'directory.sync_failed': 'AD 동기화 실패',
  'access_token.create': '외부 에이전트 토큰 발급',
  'access_token.revoke': '외부 에이전트 토큰 회수',
  'mcp.tool_call': '외부 에이전트 도구 호출',
  'pii.reveal': '민감정보 원문 열람',
  'pii.reveal_request': '민감정보 열람 요청',
  'pii.reveal_request.approve': '민감정보 열람 승인',
  'pii.reveal_request.reject': '민감정보 열람 반려',
  'pii.reveal_request.revoke': '민감정보 열람 회수',
  'audit_log.export': '감사 로그 내려받기',
}

// 30분마다 쌓여 정작 중요한 기록을 가리는 기록. 기본으로 숨기고, 필요하면 켠다.
const NOISY_ACTIONS = ['connector.sync']

// 날짜 칸의 값(YYYY-MM-DD)을 그날의 시작·끝 시각으로 바꾼다. 끝 날짜는 그날 전체를 포함한다.
const startOfDay = (day: string) => (day ? new Date(`${day}T00:00:00`).toISOString() : undefined)
const endOfDay = (day: string) => (day ? new Date(`${day}T23:59:59.999`).toISOString() : undefined)

// 원문이나 추적 기록을 열어 본 행. 누가 무엇을 봤는지 확인해야 하므로 주의 색을 쓴다.
const EXPOSURE_ACTIONS = new Set([
  'document.preview', 'document.download', 'collection.export', 'answer_trace.view', 'governance.report_download',
  'pii.reveal',
])

function rowClassName(row: AuditLogItem): string | undefined {
  if (row.action === 'auth.login_failed') return 'is-danger'
  if (EXPOSURE_ACTIONS.has(row.action)) return 'is-warning'
  return undefined
}

export default function AuditLogPage() {
  const currentUser = useAuthStore((s) => s.user)
  const [action, setAction] = useState('')
  const [fromDay, setFromDay] = useState('')
  const [toDay, setToDay] = useState('')
  const [isHidingNoise, setIsHidingNoise] = useState(true)
  const [isExporting, setIsExporting] = useState(false)
  const [exportError, setExportError] = useState<string | null>(null)
  const [page, setPage] = useState(0)

  // 화면 조회와 CSV 내려받기가 같은 조건을 쓴다(쪽 나누기만 다르다)
  const filters: Omit<AuditLogFilters, 'limit' | 'offset'> = {
    action: action || undefined,
    from_date: startOfDay(fromDay),
    to_date: endOfDay(toDay),
    // 숨길 액션을 직접 골랐다면 숨기지 않는다(고른 액션이 곧 제외돼 결과가 항상 비게 된다)
    exclude_action: isHidingNoise && !NOISY_ACTIONS.includes(action) ? NOISY_ACTIONS : undefined,
  }
  const { data, isLoading, isError, error, refetch } = useAuditLogs({
    ...filters,
    limit: PAGE_SIZE,
    offset: page * PAGE_SIZE,
  })

  const handleExport = async () => {
    setIsExporting(true)
    setExportError(null)
    try {
      await downloadAuditLogsCsv(filters)
    } catch {
      setExportError('CSV를 내려받지 못했습니다. 잠시 뒤 다시 시도하세요.')
    } finally {
      setIsExporting(false)
    }
  }

  if (currentUser?.role !== 'admin') {
    return (
      <Page>
        <EmptyState icon={<ShieldOff size={48} aria-hidden="true" />} title="관리자만 접근할 수 있습니다." />
      </Page>
    )
  }

  const items = data?.items ?? []
  const total = data?.total ?? 0
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE))
  const loginFailedCount = items.filter((row) => row.action === 'auth.login_failed').length
  const exposureCount = items.filter((row) => EXPOSURE_ACTIONS.has(row.action)).length

  return (
    <Page>
      <PageHeader title="감사 로그" subtitle="관리자와 사용자의 주요 작업 기록입니다. 요약 칸은 이 페이지에 보이는 행만 셉니다." />
      <StatStrip>
        <Stat label="전체 기록" value={total.toLocaleString('ko-KR')} />
        <Stat label="이 페이지 로그인 실패" value={loginFailedCount} tone={loginFailedCount > 0 ? 'danger' : 'default'} />
        <Stat label="이 페이지 원문·추적 열람" value={exposureCount} tone={exposureCount > 0 ? 'warning' : 'default'} />
      </StatStrip>

      <Toolbar label="감사 로그 거르기" meta={`${page + 1} / ${totalPages} 쪽`}>
        <Select
          controlSize="sm"
          aria-label="액션 거르기"
          value={action}
          onChange={(e) => {
            setAction(e.target.value)
            setPage(0)
          }}
          style={{ minWidth: 200 }}
        >
          <option value="">전체 액션</option>
          {Object.entries(ACTION_LABELS).map(([key, label]) => (
            <option key={key} value={key}>{label}</option>
          ))}
        </Select>
        <Input
          type="date"
          aria-label="시작일"
          value={fromDay}
          max={toDay || undefined}
          onChange={(e) => { setFromDay(e.target.value); setPage(0) }}
          style={{ width: 'auto' }}
        />
        <span className="ds-cell-muted" aria-hidden="true">~</span>
        <Input
          type="date"
          aria-label="종료일"
          value={toDay}
          min={fromDay || undefined}
          onChange={(e) => { setToDay(e.target.value); setPage(0) }}
          style={{ width: 'auto' }}
        />
        <label style={{ display: 'inline-flex', gap: 'var(--space-2)', alignItems: 'center', fontSize: 'var(--text-sm)' }}>
          <input
            type="checkbox"
            checked={isHidingNoise}
            onChange={(e) => { setIsHidingNoise(e.target.checked); setPage(0) }}
          />
          원천 동기화 기록 숨기기
        </label>
        <Button variant="secondary" size="sm" icon={<Download size={14} aria-hidden="true" />}
          disabled={isExporting} onClick={handleExport}>
          CSV 내려받기
        </Button>
      </Toolbar>

      <PageBody>
        {exportError && <Alert tone="danger">{exportError}</Alert>}
        {isLoading && <Spinner />}
        {isError && <ErrorAlert error={error} message="감사 로그를 불러오지 못했습니다." onRetry={() => refetch()} />}
        {!isLoading && !isError && items.length === 0 && (
          <EmptyState icon={<ScrollText size={48} aria-hidden="true" />} title="기록된 로그가 없습니다." />
        )}

        {!isLoading && !isError && items.length > 0 && (
          <>
            <div className="ds-table-wrap">
              <table className="ds-table ds-table--compact">
                <caption className="sr-only">감사 로그 목록</caption>
                <thead>
                  <tr>
                    <th scope="col">시각</th>
                    <th scope="col">사용자</th>
                    <th scope="col">액션</th>
                    <th scope="col">리소스 유형</th>
                    <th scope="col">리소스 ID</th>
                    <th scope="col">IP</th>
                    <th scope="col">상세</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((row) => (
                    <tr key={row.id} className={rowClassName(row)}>
                      <td className="ds-cell-muted" style={{ whiteSpace: 'nowrap' }}>
                        {new Date(row.created_at).toLocaleString('ko-KR')}
                      </td>
                      <td>
                        {row.username || row.email ? (
                          <>
                            {row.username}
                            {row.email && <span className="ds-cell-sub">{row.email}</span>}
                          </>
                        ) : (
                          <span className="ds-cell-muted">알 수 없음</span>
                        )}
                      </td>
                      <td style={{ fontWeight: 500 }}>{ACTION_LABELS[row.action] ?? row.action}</td>
                      <td>{row.resource_type ?? '-'}</td>
                      <td style={{ fontFamily: 'var(--font-mono)', fontSize: 'var(--text-xs)' }}>{row.resource_id ?? '-'}</td>
                      <td className="ds-cell-muted">{row.ip_address ?? '-'}</td>
                      <td className="ds-cell-muted" style={{ fontSize: 'var(--text-xs)', maxWidth: 320, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                        title={row.detail ? JSON.stringify(row.detail) : undefined}>
                        {describeAuditDetail(row.detail)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', gap: 'var(--space-3)' }}>
              <Button variant="secondary" size="sm" disabled={page === 0} onClick={() => setPage((p) => Math.max(0, p - 1))}>이전</Button>
              <span className="ds-cell-muted" style={{ fontSize: 'var(--text-sm)' }}>{page + 1} / {totalPages}</span>
              <Button variant="secondary" size="sm" disabled={page + 1 >= totalPages} onClick={() => setPage((p) => p + 1)}>다음</Button>
            </div>
          </>
        )}
      </PageBody>
    </Page>
  )
}
