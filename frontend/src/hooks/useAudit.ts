import { useQuery } from '@tanstack/react-query'
import { apiClient } from '../lib/apiClient'

export interface AuditLogItem {
  id: string
  user_id: string | null
  /** 한 사람의 이름·이메일. 로그인 실패나 삭제된 사용자의 기록에서는 비어 있다 */
  username?: string | null
  email?: string | null
  action: string
  resource_type: string | null
  resource_id: string | null
  detail: Record<string, unknown> | null
  ip_address: string | null
  created_at: string
}

interface AuditLogListResponse {
  total: number
  items: AuditLogItem[]
}

export interface AuditLogFilters {
  action?: string
  /** 이 액션들의 기록은 뺀다(예: 30분마다 쌓이는 원천 동기화) */
  exclude_action?: string[]
  /** ISO 8601. 이 시각 이후 */
  from_date?: string
  /** ISO 8601. 이 시각 이전 */
  to_date?: string
  limit?: number
  offset?: number
}

// FastAPI는 같은 이름을 반복한 `exclude_action=a&exclude_action=b`로 목록을 받는다(axios 기본은 `exclude_action[]=a`).
const REPEAT_ARRAY_PARAMS = { indexes: null } as const

export function useAuditLogs(filters: AuditLogFilters) {
  return useQuery<AuditLogListResponse>({
    queryKey: ['audit-logs', filters],
    queryFn: async () => {
      const { data } = await apiClient.get('/admin/audit-logs', { params: filters, paramsSerializer: REPEAT_ARRAY_PARAMS })
      return data
    },
  })
}

/** 같은 조건의 감사 로그를 CSV 파일로 내려받는다(쪽 나누기 없이 최대 5000건). */
export async function downloadAuditLogsCsv(filters: Omit<AuditLogFilters, 'limit' | 'offset'>): Promise<void> {
  const { data } = await apiClient.get('/admin/audit-logs/export', {
    params: filters,
    paramsSerializer: REPEAT_ARRAY_PARAMS,
    responseType: 'blob',
  })
  const url = URL.createObjectURL(data)
  const link = document.createElement('a')
  link.href = url
  link.download = 'audit-logs.csv'
  // 일부 브라우저는 문서에 붙지 않은 링크나 바로 해제한 주소의 다운로드를 놓친다
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
