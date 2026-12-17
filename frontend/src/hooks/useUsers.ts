import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { apiClient } from '../lib/apiClient'
import type { SecurityLevel } from './useDocumentMetadata'

export interface User {
  id: string
  email: string
  username: string
  role: string
  is_active: boolean
  // v3 데이터 열람등급 — 시스템 역할(role)과 별개
  clearance_level: SecurityLevel
  // local=자체 계정, ldap=사내 AD 계정, system=원천 연결용 내부 계정
  auth_source?: AuthSource
  // 소속(부서). AD 계정은 AD 값을 따른다
  department?: string | null
  created_at: string
}

export type AuthSource = "local" | "ldap" | "system"

interface UserListResponse {
  items: User[]
}

interface UpdateUserPayload {
  role?: 'viewer' | 'editor' | 'admin'
  is_active?: boolean
  clearance_level?: SecurityLevel
  // 빈 문자열이면 소속을 비운다
  department?: string
}

/** 초대할 사람 찾기 결과. 사내 주소록 수준의 정보만 담긴다. */
export interface Person {
  id: string
  username: string
  email: string
  department: string | null
  groups: string[]
}

export const PEOPLE_SEARCH_MIN_LENGTH = 2

/** 이름, 이메일, 소속으로 사람을 찾는다. 검색어가 2자보다 짧으면 부르지 않는다. */
export function usePeopleSearch(query: string) {
  const text = query.trim()
  return useQuery<Person[]>({
    queryKey: ['people', text],
    enabled: text.length >= PEOPLE_SEARCH_MIN_LENGTH,
    staleTime: 30_000,
    queryFn: async ({ signal }) => {
      const { data } = await apiClient.get<{ items: Person[] }>('/users/directory', { params: { q: text }, signal })
      return data.items
    },
  })
}

export function useUsers() {
  return useQuery<UserListResponse>({
    queryKey: ['users'],
    queryFn: async () => {
      const { data } = await apiClient.get('/users')
      return data
    },
  })
}

export function useUpdateUser() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async ({ id, payload }: { id: string; payload: UpdateUserPayload }) => {
      const { data } = await apiClient.patch(`/users/${id}`, payload)
      return data
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['users'] })
    },
  })
}

export function useDeleteUser() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async (id: string) => {
      await apiClient.delete(`/users/${id}`)
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['users'] })
    },
  })
}
