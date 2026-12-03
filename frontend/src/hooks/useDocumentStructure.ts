import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { apiClient } from '../lib/apiClient'

export interface DocumentNodeItem {
  id: string
  node_type: string
  level: number | null
  sort_order: number
  parent_node_id: string | null
  page_number: number | null
  span_start: number | null
  span_end: number | null
  text: string | null
  style: Record<string, unknown> | null
  user_corrected: boolean
  // compact 목록에서만 온다. text가 잘렸을 때의 원래 길이.
  text_length?: number | null
}

export interface DocumentNodesResult {
  document_id: string
  run_id: string | null
  nodes: DocumentNodeItem[]
}

// 목록은 compact(본문 앞 80자, style 없음)로 받는다. 988쪽 문서는 전체가 약 4~5MB였다(2026-11-16).
// 선택한 노드의 전체 본문과 style은 useDocumentNode로 따로 받는다.
export function useDocumentNodes(documentId: string, enabled = true) {
  return useQuery<DocumentNodesResult>({
    queryKey: ['documents', documentId, 'nodes', 'compact'],
    queryFn: async () => {
      const { data } = await apiClient.get(`/documents/${documentId}/nodes`, { params: { compact: true } })
      return data
    },
    enabled: enabled && !!documentId,
  })
}

export function useDocumentNode(documentId: string, nodeId: string | null) {
  return useQuery<DocumentNodeItem>({
    queryKey: ['documents', documentId, 'nodes', 'detail', nodeId],
    queryFn: async () => {
      const { data } = await apiClient.get(`/documents/${documentId}/nodes/${nodeId}`)
      return data
    },
    enabled: !!documentId && !!nodeId,
  })
}

export function useUpdateDocumentNode() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({
      documentId, nodeId, level, nodeType, styleName, fontSize, fontName,
    }: {
      documentId: string; nodeId: string; level?: number; nodeType?: string
      // 메타 정보 생성.txt 2절 — HWP/HWPX/Docling 경로처럼 자동 생성이
      // 불가능한 노드의 style_name/font_size/font_name 수동 보정.
      styleName?: string; fontSize?: number; fontName?: string
    }) => {
      const { data } = await apiClient.patch(`/documents/${documentId}/nodes/${nodeId}`, {
        level: level ?? null,
        node_type: nodeType ?? null,
        style_name: styleName || null,
        font_size: fontSize ?? null,
        font_name: fontName || null,
      })
      return data as DocumentNodeItem
    },
    onSuccess: (_data, { documentId }) => {
      queryClient.invalidateQueries({ queryKey: ['documents', documentId, 'nodes'] })
    },
  })
}

// 구조 탭에서 고른 여러 노드의 유형이나 제목 레벨을 한 번에 바꾼다
export function useBulkCorrectNodes() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({ documentId, nodeIds, level, nodeType }: {
      documentId: string; nodeIds: string[]; level?: number; nodeType?: string
    }) => {
      const { data } = await apiClient.patch<{ updated: number }>(`/documents/${documentId}/nodes`, {
        node_ids: nodeIds,
        level: level ?? null,
        node_type: nodeType ?? null,
      })
      return data
    },
    onSuccess: (_data, { documentId }) => {
      queryClient.invalidateQueries({ queryKey: ['documents', documentId, 'nodes'] })
    },
  })
}

export interface CleaningChangeItem {
  id: string
  rule_id: string | null
  rule_key: string | null
  rule_name: string | null
  node_id: string | null
  before_sample: string | null
  after_sample: string | null
  change_count: number
  sample_matches: string[] | null
  created_at: string
}

export interface CleaningChangesResult {
  document_id: string
  run_id: string | null
  total_changes: number
  distinct_rule_count: number
  changes: CleaningChangeItem[]
}

export function useCleaningChanges(documentId: string, enabled = true) {
  return useQuery<CleaningChangesResult>({
    queryKey: ['documents', documentId, 'cleaning-changes'],
    queryFn: async () => {
      const { data } = await apiClient.get(`/documents/${documentId}/cleaning-changes`)
      return data
    },
    enabled: enabled && !!documentId,
  })
}

export interface DictionaryApplicationItem {
  id: string
  dictionary_type: 'STOPWORD' | 'SYNONYM' | 'USER_DICT'
  entry_id: string | null
  dictionary_version: number
  original_text: string
  normalized_text: string | null
  node_id: string | null
  chunk_id: string | null
  start_offset: number | null
  end_offset: number | null
  reverted: boolean
  created_at: string
  // v3 마일스톤 6: 적용 자리의 앞뒤 문맥(이전 기록은 없음)과 사전 항목 이름
  context_before?: string | null
  context_after?: string | null
  entry_term?: string | null
}

export interface DictionaryApplicationsResult {
  document_id: string
  run_id: string | null
  pending_revert_count: number
  applications: DictionaryApplicationItem[]
  // 이 문서에서 끈 사전 항목 id
  excluded_entry_ids?: string[]
}

export interface DictionaryExclusionItem {
  entry_id: string
  term: string | null
  entry_type: string | null
  created_at: string
}

// 이 문서에서 끈 사전 항목. 재처리 뒤에는 적용 기록이 없어지므로 다시 켜려면 이 목록이 필요하다.
export function useDictionaryExclusions(documentId: string) {
  return useQuery<{ document_id: string; entries: DictionaryExclusionItem[] }>({
    queryKey: ['documents', documentId, 'dictionary-applications', 'exclusions'],
    queryFn: async () => {
      const { data } = await apiClient.get(`/documents/${documentId}/dictionary-exclusions`)
      return data
    },
    enabled: !!documentId,
  })
}

// 문서 하나에서만 사전 항목을 끄거나 다시 켠다. 다음 처리(재처리)부터 반영된다.
export function useToggleDictionaryExclusion() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({ documentId, entryId, exclude }: { documentId: string; entryId: string; exclude: boolean }) => {
      const url = `/documents/${documentId}/dictionary-exclusions/${entryId}`
      await (exclude ? apiClient.put(url) : apiClient.delete(url))
    },
    onSuccess: (_data, { documentId }) => {
      queryClient.invalidateQueries({ queryKey: ['documents', documentId, 'dictionary-applications'] })
    },
  })
}

export function useDictionaryApplications(documentId: string, enabled = true) {
  return useQuery<DictionaryApplicationsResult>({
    queryKey: ['documents', documentId, 'dictionary-applications'],
    queryFn: async () => {
      const { data } = await apiClient.get(`/documents/${documentId}/dictionary-applications`)
      return data
    },
    enabled: enabled && !!documentId,
  })
}

export function useRevertDictionaryApplication() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({ documentId, appId }: { documentId: string; appId: string }) => {
      const { data } = await apiClient.post(
        `/documents/${documentId}/dictionary-applications/${appId}/revert`,
      )
      return data as DictionaryApplicationItem
    },
    onSuccess: (_data, { documentId }) => {
      queryClient.invalidateQueries({ queryKey: ['documents', documentId, 'dictionary-applications'] })
    },
  })
}

export interface PiiDetectionItem {
  id: string
  entity_type: string
  action: 'MARK' | 'MASK' | 'TOKENIZE' | 'REMOVE' | 'EXCLUDE_EMBEDDING'
  masked_value: string | null
  page_number: number | null
  node_id: string | null
  start_offset: number | null
  end_offset: number | null
  confidence: number | null
  approved_by: string | null
  approved_at: string | null
  rejected: boolean
  created_at: string
}

/** 결정이 가림 여부를 바꾸면 서버가 문서를 민감정보 단계부터 다시 처리한다(2026-12-03). 그 결과. */
export interface PiiReflectResult {
  reflect_run_id?: string | null
  // 결정은 저장했지만 다시 처리를 시작하지 못한 이유
  reflect_error?: string | null
}

export interface PiiDetectionsResult extends PiiReflectResult {
  document_id: string
  run_id: string | null
  detections: PiiDetectionItem[]
  // 문서 편집 권한이 있어 적용 / 적용 안 함을 바꿀 수 있는지
  can_decide?: boolean
  // 앞서 바꾼 결정을 반영하는 처리가 도는 중인지. 그동안은 결정을 바꿀 수 없다
  reflecting?: boolean
}

const REFLECT_POLL_MS = 3_000

export function usePiiDetections(documentId: string, enabled = true) {
  return useQuery<PiiDetectionsResult>({
    queryKey: ['documents', documentId, 'pii'],
    queryFn: async () => {
      const { data } = await apiClient.get(`/documents/${documentId}/pii`)
      return data
    },
    enabled: enabled && !!documentId,
    // 반영이 끝나면 새 탐지 목록과 결정 단추가 돌아오도록 그동안만 다시 읽는다
    refetchInterval: (query) => (query.state.data?.reflecting ? REFLECT_POLL_MS : false),
  })
}

// 다시 처리가 시작되면 문서 상태와 청크 같은 다른 탭도 바뀌므로 문서 쪽 데이터를 모두 다시 읽는다
function refreshAfterDecision(queryClient: ReturnType<typeof useQueryClient>, documentId: string) {
  queryClient.invalidateQueries({ queryKey: ['documents', documentId] })
}

function useDecidePii(action: 'approve' | 'reject') {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({ documentId, detectionId }: { documentId: string; detectionId: string }) => {
      const { data } = await apiClient.post(`/documents/${documentId}/pii/${detectionId}/${action}`)
      return data as PiiDetectionItem & PiiReflectResult
    },
    onSuccess: (_data, { documentId }) => refreshAfterDecision(queryClient, documentId),
  })
}

export function useApprovePii() {
  return useDecidePii('approve')
}

export function useRejectPii() {
  return useDecidePii('reject')
}

/** 민감정보 탭의 탐지에 조치를 적용(approve=true)하거나 적용하지 않는다. detectionIds를 주면 고른 탐지만, 없으면 전체를 바꾼다.
 * 가림 여부가 바뀌면 서버가 바로 다시 처리해 본문과 검색 데이터에 반영한다. */
export function useBulkReviewPii() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({ documentId, approve, detectionIds }: {
      documentId: string; approve: boolean; detectionIds?: string[]
    }) => {
      const { data } = await apiClient.post(
        `/documents/${documentId}/pii/${approve ? 'approve-all' : 'reject-all'}`,
        detectionIds ? { detection_ids: detectionIds } : undefined,
      )
      return data as PiiDetectionsResult
    },
    onSuccess: (data, { documentId }) => {
      queryClient.setQueryData(['documents', documentId, 'pii'], data)
      if (data.reflect_run_id) refreshAfterDecision(queryClient, documentId)
    },
  })
}

/** 민감정보 탭의 원문을 한 번에 연다(관리자 전용). 원문이 저장되지 않은 탐지는 결과에 없다. */
// 원문 열람이 거부되면(승인 회수나 만료) 열람 상태를 다시 읽어 화면이 요청 양식으로 돌아가게 한다(2026-12-03)
function refreshRevealStatusOnDenied(queryClient: ReturnType<typeof useQueryClient>, error: unknown, documentId: string) {
  const status = (error as { response?: { status?: number } })?.response?.status
  if (status === 403) queryClient.invalidateQueries({ queryKey: ['pii-reveal', 'mine', documentId] })
}

export function useRevealAllPii() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({ documentId }: { documentId: string }) => {
      const { data } = await apiClient.post(`/documents/${documentId}/pii/reveal-all`)
      return data as { values: Record<string, string> }
    },
    onError: (error, { documentId }) => refreshRevealStatusOnDenied(queryClient, error, documentId),
  })
}

export function useRevealPii() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({ documentId, detectionId }: { documentId: string; detectionId: string }) => {
      const { data } = await apiClient.post(`/documents/${documentId}/pii/${detectionId}/reveal`)
      return data as { value: string }
    },
    onError: (error, { documentId }) => refreshRevealStatusOnDenied(queryClient, error, documentId),
  })
}
