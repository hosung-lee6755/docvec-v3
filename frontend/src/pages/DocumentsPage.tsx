import { useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { Upload, Trash2, X, RefreshCw } from 'lucide-react'
import { useDocuments, useDeleteDocument, useBatchDeleteDocuments, useBatchReprocessDocuments, useBatchMoveDocuments, summarizeMoveResults, type DocumentLifecycleFilter, type DocumentQualityFilter, type DocumentSortBy } from '../hooks/useDocuments'
import { PAGE_SIZE_OPTIONS, readDocumentListView, withDocumentListChange, withDocumentListPage, type DocumentListChange } from '../lib/documentListParams'
import { useCollections } from '../hooks/useCollections'
import { PROCESSING_FILTER_VALUE, STATUS_FILTER_OPTIONS, statusFilterValue } from '../lib/documentStatus'
import { useDocumentStats } from '../hooks/useDocumentStats'
import { LIFECYCLE_FILTER_LABELS } from '../lib/documentLifecycle'
import { DocumentsTable } from '../components/documents/DocumentsTable'
import { UploadModal } from '../components/documents/UploadModal'
import MoveCollectionControl from '../components/documents/MoveCollectionControl'
import { Alert, BulkActionBar, Button, Card, EmptyState, ErrorAlert, IconButton, Page, PageHeader, SearchInput, Select, Spinner, Stat, StatStrip, Toolbar } from '../components/ui'
import '../styles/screens/documents.css'

// v3 마일스톤 6: 최근 처리 결과의 품질로 문서를 거른다
const QUALITY_FILTER_LABELS: Record<DocumentQualityFilter, string> = {
  low_ocr: 'OCR 신뢰도 낮은 쪽 있음',
  warning: '경고·부분 실패',
  failure: '처리 실패',
}

// 요약 띠의 '검토 대기', '실패' 칸은 사이드바 링크와 같은 상태 값으로 거른다.
const REVIEW_WAITING_STATUS = statusFilterValue('WAITING_REVIEW')
const FAILED_STATUS = 'FAILED'

export default function DocumentsPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const { projectId } = useParams<{ projectId?: string }>()
  const [searchParams, setSearchParams] = useSearchParams()
  const [showUploadModal, setShowUploadModal] = useState(false)
  const [filterCollectionId, setFilterCollectionId] = useState(() => searchParams.get('collection') ?? '')
  const [filterStatus, setFilterStatus] = useState('')
  const [uploadNotice, setUploadNotice] = useState<string | null>(null)
  // 쪽·표시 건수·정렬·검색어·품질·버전 거르기는 주소가 원본이다. 상세에서 뒤로 오면 보던 쪽과 거르기가 그대로다(2026-11-27)
  const view = readDocumentListView(searchParams)
  const { page, limit, sortBy, order, quality: filterQuality, lifecycle: filterLifecycle, filename: filenameFilter } = view
  const [filenameInput, setFilenameInput] = useState(filenameFilter)
  // 주소만 고친다(기록을 늘리지 않는다). 뒤로가기는 문서 상세에서 목록으로 한 번에 돌아온다
  const changeView = (change: DocumentListChange) =>
    setSearchParams((prev) => withDocumentListChange(prev, change), { replace: true })
  const goToPage = (next: number) =>
    setSearchParams((prev) => withDocumentListPage(prev, next), { replace: true })

  useEffect(() => {
    const id = setTimeout(() => {
      const trimmed = filenameInput.trim()
      if (trimmed !== filenameFilter) changeView({ filename: trimmed })
    }, 300)
    return () => clearTimeout(id)
    // changeView 는 렌더마다 새로 만들어지지만 하는 일은 같다. 입력이 바뀔 때만 다시 건다
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filenameInput, filenameFilter])

  // Deep-link support: ?collection=<id> (e.g. clicking a collection name in the
  // collections list). Always sync — including clearing back to '' when the
  // param is absent — otherwise navigating from a collection-filtered link to
  // the plain "문서" nav item leaves the previous filter stuck (component
  // doesn't remount, only searchParams changes) and the list silently stays
  // empty/filtered with no visible cause.
  useEffect(() => {
    setFilterCollectionId(searchParams.get('collection') ?? '')
  }, [searchParams])

  // Deep-link support: ?status=<status> (e.g. the "검토 대기" nav link) — same
  // always-sync rationale as the collection filter above.
  useEffect(() => {
    setFilterStatus(statusFilterValue(searchParams.get('status') ?? ''))
  }, [searchParams])

  useEffect(() => {
    if ((location.state as { openUpload?: boolean } | null)?.openUpload) {
      setShowUploadModal(true)
      navigate(location.pathname, { replace: true, state: null })
    }
  }, [location, navigate])

  const { data, isLoading, isError, error, refetch } = useDocuments({
    page,
    limit,
    collectionId: filterCollectionId,
    projectId,
    status: filterStatus,
    filename: filenameFilter,
    quality: filterQuality,
    lifecycle: filterLifecycle,
    sortBy,
    order,
  })
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / limit))

  // 거르기·정렬·표시 건수를 바꾸면 changeView 가 1쪽으로 보낸다. 예전에는 effect 로 되돌려, 화면을 처음 그릴
  // 때도 1쪽이 되어 상세에서 뒤로 오면 보던 쪽을 잃었다. 문서가 지워져 쪽 수가 줄었으면 마지막 쪽으로 간다
  useEffect(() => {
    if (data && page > totalPages) goToPage(totalPages)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, page, totalPages])

  // 상세에서 돌아오면 방금 연 문서 행을 화면 가운데로 가져와 이어서 볼 수 있게 한다
  const openedDocumentId = (location.state as { openedDocumentId?: string } | null)?.openedDocumentId
  const scrolledForKey = useRef<string | null>(null)
  useEffect(() => {
    if (!openedDocumentId || !data?.items.some((d) => d.id === openedDocumentId)) return
    if (scrolledForKey.current === location.key) return
    scrolledForKey.current = location.key
    document.querySelector(`[data-document-id="${CSS.escape(openedDocumentId)}"]`)?.scrollIntoView?.({ block: 'center' })
  }, [openedDocumentId, data, location.key])
  const deleteDoc = useDeleteDocument()
  const batchDelete = useBatchDeleteDocuments()
  const batchReprocess = useBatchReprocessDocuments()
  const batchMove = useBatchMoveDocuments()
  const [moveSummary, setMoveSummary] = useState<{ text: string; isError: boolean } | null>(null)
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set())
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)
  const [confirmBulkDelete, setConfirmBulkDelete] = useState(false)
  const [reprocessSummary, setReprocessSummary] = useState<string | null>(null)
  const { data: collectionsData } = useCollections(projectId)

  // 요약 띠는 /stats 값을 쓴다. 한 페이지만 세면 표시 건수에 따라 값이 달라졌다. 프로젝트 화면이면 그 프로젝트만 센다
  // 요약 카드 범위는 목록 범위와 같다. 컬렉션 필터가 있으면 그 컬렉션, 없으면 프로젝트 전체
  const { data: stats } = useDocumentStats(undefined, { projectId, collectionId: filterCollectionId || undefined })
  const statsScopeLabel = filterCollectionId
    ? `컬렉션: ${collectionsData?.items.find((c) => c.id === filterCollectionId)?.name ?? '선택한 컬렉션'}`
    : projectId ? '프로젝트 전체' : '전체 문서'
  const waitingCount = stats?.waiting_review ?? 0
  const failedCount = stats?.failed ?? 0

  const toggleSort = (column: DocumentSortBy) => {
    if (sortBy === column) changeView({ order: order === 'asc' ? 'desc' : 'asc' })
    else changeView({ sortBy: column, order: 'asc' })
  }

  // 상태·컬렉션 필터는 URL이 원본이다. 화면 안에서 바꿀 때도 URL을 고쳐야 사이드바 강조와
  // 새로고침 결과가 지금 보이는 목록과 어긋나지 않는다. 상태값은 위 effect가 URL에서 다시 읽는다.
  const setUrlFilter = (key: 'status' | 'collection', value: string) => {
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev)
      if (value) next.set(key, value)
      else next.delete(key)
      next.delete('page')  // 거르기가 바뀌면 결과 범위가 달라지므로 1쪽으로 간다
      return next
    }, { replace: true })
  }

  const hasActiveFilters = !!(filterCollectionId || filterStatus || filterQuality || filterLifecycle || filenameFilter)
  const clearFilters = () => {
    setSearchParams((prev) => {
      const next = withDocumentListChange(prev, { filename: '', quality: '', lifecycle: '' })
      next.delete('status')
      next.delete('collection')
      return next
    }, { replace: true })
    setFilenameInput('')
  }

  const toggleSelect = (id: string) =>
    setSelectedIds((prev) => {
      const next = new Set(prev)
      next.has(id) ? next.delete(id) : next.add(id)
      return next
    })

  const toggleAll = () =>
    setSelectedIds((prev) =>
      prev.size > 0 && prev.size === (data?.items.length ?? 0)
        ? new Set()
        : new Set(data?.items.map((d) => d.id) ?? [])
    )

  const clearSelection = () => {
    setSelectedIds(new Set())
    setConfirmBulkDelete(false)
  }

  const handleBulkReprocess = () => {
    const ids = [...selectedIds]
    batchReprocess.mutate(ids, {
      onSuccess: (result) => {
        const queued = result.results.filter((r) => r.status === 'queued').length
        const skipped = result.results.filter((r) => r.status === 'skipped').length
        const failed = result.results.filter((r) => r.status === 'failed').length
        setReprocessSummary(
          `재처리 시작 ${queued}건` +
          (skipped ? `, 건너뜀 ${skipped}건(실패 상태 아님)` : '') +
          (failed ? `, 실패 ${failed}건` : ''),
        )
        setSelectedIds(new Set())
      },
    })
  }

  const handleBulkMove = (collectionId: string) => {
    batchMove.mutate({ ids: [...selectedIds], collectionId }, {
      onSuccess: (result) => {
        setMoveSummary(summarizeMoveResults(result.results))
        setSelectedIds(new Set())
      },
    })
  }

  const handleBulkDelete = () => batchDelete.mutate([...selectedIds], {
    onSuccess: () => { setSelectedIds(new Set()); setConfirmBulkDelete(false) },
  })

  return (
    <Page>
      <PageHeader
        title="문서"
        actions={
          <Button variant="primary" icon={<Upload size={14} />} onClick={() => setShowUploadModal(true)}>
            문서 업로드
          </Button>
        }
      />

      <p className="documents-stat-scope" data-testid="stat-scope">{statsScopeLabel}</p>
      <StatStrip>
        {/* 네 칸 모두 누르면 목록을 그 범위로 거른다. '전체'는 상태만이 아니라 모든 거르기를 지운다(2026-11-27) */}
        <Stat
          label="전체"
          value={stats?.total_documents ?? 0}
          isActive={!hasActiveFilters}
          onClick={clearFilters}
        />
        <Stat
          label="처리 중"
          value={stats?.processing ?? 0}
          isActive={filterStatus === PROCESSING_FILTER_VALUE}
          onClick={() => setUrlFilter('status', PROCESSING_FILTER_VALUE)}
        />
        <Stat
          label="검토 대기"
          value={waitingCount}
          tone={waitingCount > 0 ? 'warning' : 'default'}
          isActive={filterStatus === REVIEW_WAITING_STATUS}
          onClick={() => setUrlFilter('status', REVIEW_WAITING_STATUS)}
        />
        <Stat
          label="실패"
          value={failedCount}
          tone={failedCount > 0 ? 'danger' : 'default'}
          isActive={filterStatus === FAILED_STATUS}
          onClick={() => setUrlFilter('status', FAILED_STATUS)}
        />
      </StatStrip>

      <Toolbar label="문서 거르기" meta={`${data?.total ?? 0}건`}>
        <SearchInput
          label="파일명 검색"
          placeholder="파일명 검색..."
          value={filenameInput}
          onChange={(e) => setFilenameInput(e.target.value)}
        />
        <Select
          controlSize="sm"
          aria-label="컬렉션으로 거르기"
          value={filterCollectionId}
          onChange={(e) => setUrlFilter('collection', e.target.value)}
          style={{ width: 180 }}
        >
          <option value="">전체 컬렉션</option>
          {collectionsData?.items.map((c) => (
            <option key={c.id} value={c.id}>{c.name}</option>
          ))}
        </Select>

        <Select
          controlSize="sm"
          aria-label="상태로 거르기"
          value={filterStatus}
          onChange={(e) => setUrlFilter('status', e.target.value)}
          style={{ width: 140 }}
        >
          <option value="">전체 상태</option>
          <option value={PROCESSING_FILTER_VALUE}>처리 중(전체)</option>
          {STATUS_FILTER_OPTIONS.map(({ value, label }) => (
            <option key={value} value={value}>{label}</option>
          ))}
        </Select>

        <Select
          controlSize="sm"
          value={filterQuality}
          onChange={(e) => changeView({ quality: e.target.value as DocumentQualityFilter | '' })}
          style={{ width: 170 }}
          aria-label="처리 품질로 거르기"
        >
          <option value="">전체 품질</option>
          {Object.entries(QUALITY_FILTER_LABELS).map(([value, label]) => (
            <option key={value} value={value}>{label}</option>
          ))}
        </Select>

        <Select
          controlSize="sm"
          value={filterLifecycle}
          onChange={(e) => changeView({ lifecycle: e.target.value as DocumentLifecycleFilter | '' })}
          style={{ width: 200 }}
          aria-label="버전·보관 상태로 거르기"
        >
          <option value="">기본(이전 버전 숨김)</option>
          {Object.entries(LIFECYCLE_FILTER_LABELS).map(([value, label]) => (
            <option key={value} value={value}>{label}</option>
          ))}
        </Select>

        {hasActiveFilters && (
          <Button variant="ghost" size="sm" icon={<X size={14} />} onClick={clearFilters}>
            필터 초기화
          </Button>
        )}

        <Select
          controlSize="sm"
          aria-label="표시 건수"
          value={limit}
          onChange={(e) => changeView({ limit: Number(e.target.value) })}
          style={{ width: 110 }}
        >
          {PAGE_SIZE_OPTIONS.map((n) => (
            <option key={n} value={n}>{n}건씩 보기</option>
          ))}
        </Select>
      </Toolbar>

      <BulkActionBar count={selectedIds.size} onClear={clearSelection}>
        {confirmBulkDelete ? (
          <>
            <span>정말 삭제하시겠습니까?</span>
            <button type="button" disabled={batchDelete.isPending} onClick={handleBulkDelete}>확인</button>
            <button type="button" onClick={() => setConfirmBulkDelete(false)}>취소</button>
          </>
        ) : (
          <>
            <button type="button" disabled={batchReprocess.isPending} onClick={handleBulkReprocess}>
              <RefreshCw size={12} aria-hidden="true" /> {batchReprocess.isPending ? '재처리 요청 중...' : '선택 재처리'}
            </button>
            <MoveCollectionControl
              collections={collectionsData?.items ?? []}
              isPending={batchMove.isPending}
              onMove={handleBulkMove}
            />
            <button type="button" className="is-danger" onClick={() => setConfirmBulkDelete(true)}>
              <Trash2 size={12} aria-hidden="true" /> 선택 삭제
            </button>
          </>
        )}
      </BulkActionBar>

      {uploadNotice && (
        <Alert tone="info">
          <div className="documents-notice">
            <span>{uploadNotice}</span>
            <IconButton label="닫기" onClick={() => setUploadNotice(null)}>
              <X size={14} />
            </IconButton>
          </div>
        </Alert>
      )}

      {batchReprocess.isError && <ErrorAlert error={batchReprocess.error} message="선택한 문서를 재처리하지 못했습니다." />}
      {batchDelete.isError && <ErrorAlert error={batchDelete.error} message="선택한 문서를 삭제하지 못했습니다." />}
      {deleteDoc.isError && <ErrorAlert error={deleteDoc.error} message="문서를 삭제하지 못했습니다." />}

      {batchMove.isError && <ErrorAlert error={batchMove.error} message="선택한 문서를 옮기지 못했습니다." />}
      {moveSummary && (
        <Alert tone={moveSummary.isError ? 'warning' : 'success'}>
          <div className="documents-notice">
            <span>{moveSummary.text}</span>
            <IconButton label="닫기" onClick={() => setMoveSummary(null)}>
              <X size={14} />
            </IconButton>
          </div>
        </Alert>
      )}

      {reprocessSummary && (
        <Alert tone="success">
          <div className="documents-notice">
            <span>{reprocessSummary}</span>
            <IconButton label="닫기" onClick={() => setReprocessSummary(null)}>
              <X size={14} />
            </IconButton>
          </div>
        </Alert>
      )}

      {isError && (
        <ErrorAlert error={error} message="문서 목록을 불러오지 못했습니다." onRetry={() => refetch()} />
      )}

      {isLoading ? (
        <div className="documents-center"><Spinner /></div>
      ) : isError ? null : !data?.items.length ? (
        hasActiveFilters ? (
          <EmptyState
            title="조건에 맞는 문서가 없습니다."
            description="필터를 바꾸거나 초기화해 보세요."
            action={<Button variant="secondary" size="sm" icon={<X size={14} />} onClick={clearFilters}>필터 초기화</Button>}
          />
        ) : (
          <EmptyState title="업로드된 문서가 없습니다." />
        )
      ) : (
        <Card isFlush>
          <DocumentsTable
            documents={data?.items}
            sortBy={sortBy}
            order={order}
            selectedIds={selectedIds}
            confirmDeleteId={confirmDeleteId}
            collectionsMap={Object.fromEntries(collectionsData?.items.map((c) => [c.id, c.name]) ?? [])}
            onToggleSort={toggleSort}
            onToggleSelect={toggleSelect}
            onToggleAll={toggleAll}
            onConfirmDelete={(id) => { deleteDoc.mutate(id); setConfirmDeleteId(null) }}
            onCancelDelete={() => setConfirmDeleteId(null)}
            onDeleteClick={setConfirmDeleteId}
            onDocumentClick={(id) => {
              // 지금 목록 기록에 연 문서를 남겨 둔다. 뒤로 오면 그 행으로 스크롤한다
              navigate(`${location.pathname}${location.search}`, { replace: true, state: { openedDocumentId: id } })
              navigate(
                projectId ? `/projects/${projectId}/documents/${id}` : `/documents/${id}`,
                // 상세의 "문서 목록"이 지금 거른 목록(?collection=, ?page= 등)으로 돌아오게 한다
                { state: { backTo: `${location.pathname}${location.search}` } },
              )
            }}
            recentDocumentId={openedDocumentId}
            isDeleting={deleteDoc.isPending}
          />
          <div className="documents-pager">
            <Button size="sm" variant="secondary" onClick={() => goToPage(Math.max(1, page - 1))} disabled={page <= 1}>
              이전
            </Button>
            <span>{page} / {totalPages} 페이지 (총 {data.total}건)</span>
            <Button size="sm" variant="secondary" onClick={() => goToPage(Math.min(totalPages, page + 1))} disabled={page >= totalPages}>
              다음
            </Button>
          </div>
        </Card>
      )}

      {showUploadModal && (
        <UploadModal
          isOpen={showUploadModal}
          onClose={() => setShowUploadModal(false)}
          onUploaded={(message) => setUploadNotice(message)}
          projectId={projectId}
          defaultCollectionId={filterCollectionId}
        />
      )}
    </Page>
  )
}
