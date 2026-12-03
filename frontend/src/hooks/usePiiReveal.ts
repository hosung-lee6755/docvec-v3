import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { apiClient } from '../lib/apiClient'

// 민감정보 원문 열람 요청(2026-12-03). 관리자가 아닌 사용자는 요청하고 승인받은 동안만 원문을 본다.

export type PiiRevealStatusValue = 'pending' | 'approved' | 'rejected' | 'revoked'

export interface PiiRevealRequest {
  id: string
  document_id: string
  document_name: string | null
  requester_id: string
  requester_name: string | null
  reason: string
  status: PiiRevealStatusValue
  decided_by_name: string | null
  decided_at: string | null
  decision_note: string | null
  expires_at: string | null
  created_at: string
  is_active: boolean
}

export interface PiiRevealStatus {
  can_reveal: boolean
  request: PiiRevealRequest | null
}

export interface PiiRevealRequestList {
  items: PiiRevealRequest[]
  pending_count: number
}

const KEY = ['pii-reveal'] as const
const PENDING_REFRESH_MS = 60_000

export function usePiiRevealStatus(documentId: string) {
  return useQuery<PiiRevealStatus>({
    queryKey: [...KEY, 'mine', documentId],
    queryFn: async () => (await apiClient.get('/pii-reveal-requests/mine', { params: { document_id: documentId } })).data,
    // 관리자가 승인하면 원문 단추가 생기고, 회수되거나 만료되면 다시 사라지도록 탭을 연 채로도 가끔 다시 읽는다
    refetchInterval: (query) => {
      const request = query.state.data?.request
      if (request?.status === 'pending') return 30_000
      return request?.is_active ? 60_000 : false
    },
  })
}

export function useRequestPiiReveal() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({ documentId, reason }: { documentId: string; reason: string }) =>
      (await apiClient.post<PiiRevealRequest>('/pii-reveal-requests', { document_id: documentId, reason })).data,
    onSuccess: (_data, { documentId }) => {
      queryClient.invalidateQueries({ queryKey: [...KEY, 'mine', documentId] })
    },
  })
}

export function usePiiRevealRequests(status: PiiRevealStatusValue | undefined, enabled = true) {
  return useQuery<PiiRevealRequestList>({
    queryKey: [...KEY, 'list', status ?? 'all'],
    queryFn: async () => (await apiClient.get('/pii-reveal-requests', { params: status ? { status } : undefined })).data,
    enabled,
    refetchInterval: PENDING_REFRESH_MS,
  })
}

export type PiiRevealAction = 'approve' | 'reject' | 'revoke'

export function useDecidePiiReveal() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({ requestId, action, note }: { requestId: string; action: PiiRevealAction; note?: string }) => {
      const body = action === 'revoke' ? undefined : { note: note?.trim() || null }
      return (await apiClient.post<PiiRevealRequest>(`/pii-reveal-requests/${requestId}/${action}`, body)).data
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: KEY })
    },
  })
}
