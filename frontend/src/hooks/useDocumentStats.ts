import { useQuery } from '@tanstack/react-query'
import type { Query } from '@tanstack/react-query'
import { apiClient } from '../lib/apiClient'

/** /stats: 사용자에게 보이는 문서 전체의 상태별 건수. 대시보드와 문서 화면 요약 띠가 같이 쓴다. */
export interface DocumentStats {
  total_documents: number
  processing: number
  indexed: number
  waiting_review: number
  failed: number
  collections: number
}

export const DOCUMENT_STATS_QUERY_KEY = ['stats'] as const
const STATS_REFRESH_MS = 10000

export interface DocumentStatsScope {
  projectId?: string
  collectionId?: string
}

export async function fetchDocumentStats(scope: DocumentStatsScope = {}): Promise<DocumentStats> {
  const params: Record<string, string> = {}
  if (scope.projectId) params.project_id = scope.projectId
  if (scope.collectionId) params.collection_id = scope.collectionId
  const { data } = await apiClient.get<DocumentStats>('/stats', {
    params: Object.keys(params).length > 0 ? params : undefined,
  })
  return data
}

/**
 * 문서 상태별 건수를 서버에서 센 값으로 받는다.
 *
 * 문서 화면 요약 띠가 지금 받은 한 페이지의 문서만 세어, 20건씩 보면 "처리 중 0", 100건씩 보면 "처리 중 1"처럼 표시 건수에
 * 따라 값이 달라지고 대시보드와도 달랐다(2026-11-26). 대시보드와 같은 질의 키를 써 두 화면이 같은 값을 보인다.
 * 프로젝트 문서 화면은 projectId 를 주어 목록과 같은 프로젝트 문서만 센다. 주지 않으면 모든 프로젝트를 세어
 * "전체 70" 옆 목록이 26건으로 서로 달랐다(2026-11-26).
 */
export type StatsRefetchInterval = number | false | ((query: Query<DocumentStats>) => number | false)

/** 컬렉션 범위를 주면 그 컬렉션 문서만 센다. 프로젝트 범위와 함께 주면 둘 다 적용한다(목록 거르기와 같다). */
export function useDocumentStats(
  refetchInterval: StatsRefetchInterval = STATS_REFRESH_MS,
  scope: DocumentStatsScope = {},
) {
  const { projectId, collectionId } = scope
  const scopeKey = [
    ...(projectId ? ['project', projectId] : []),
    ...(collectionId ? ['collection', collectionId] : []),
  ]
  return useQuery({
    queryKey: scopeKey.length > 0 ? [...DOCUMENT_STATS_QUERY_KEY, ...scopeKey] : DOCUMENT_STATS_QUERY_KEY,
    queryFn: () => fetchDocumentStats(scope),
    refetchInterval,
  })
}
