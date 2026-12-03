import axios, { AxiosError } from 'axios'
import { useAuthStore } from '../store/authStore'

export const apiClient = axios.create({
  baseURL: '/api/v1',
  withCredentials: true,
})

// Shared in-flight refresh promise to prevent N parallel refresh calls
let refreshPromise: Promise<string> | null = null

type AuthUser = NonNullable<ReturnType<typeof useAuthStore.getState>['user']>

/** 토큰 주인의 사용자 정보. 읽지 못하면 null(그때는 화면의 사용자 정보를 그대로 둔다). */
async function fetchTokenOwner(token: string): Promise<AuthUser | null> {
  try {
    const { data } = await axios.get<AuthUser>('/api/v1/auth/me', { headers: { Authorization: `Bearer ${token}` } })
    return data?.id ? data : null
  } catch {
    return null
  }
}

async function refreshAccessToken(): Promise<string> {
  const state = useAuthStore.getState()
  const user = state.user

  // If no user data, cannot refresh — must logout
  if (!user) {
    throw new Error('No user data available for refresh')
  }

  try {
    const { data } = await axios.post('/api/v1/auth/refresh', {}, { withCredentials: true })
    // 로그인 유지 쿠키는 같은 브라우저의 모든 탭이 함께 쓴다. 다른 탭에서 다른 계정으로 로그인했으면 새 토큰은
    // 그 계정 것이므로, 화면의 사용자 정보도 새 토큰의 주인으로 맞춘다. 예전에는 관리자로 보이는 탭이
    // 조회자 토큰으로 요청해 원문 보기가 거절됐다(2026-12-03)
    const owner = await fetchTokenOwner(data.access_token)
    state.setAuth(owner ?? user, data.access_token)
    return data.access_token
  } catch (error) {
    state.clearAuth()
    throw error
  }
}

apiClient.interceptors.request.use((config) => {
  const token = useAuthStore.getState().accessToken
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

apiClient.interceptors.response.use(
  (response) => response,
  async (error) => {
    const originalRequest = error.config

    // Check if this is a 401 and not a retry (to avoid infinite loops)
    const is401 = error.response?.status === 401
    const hasRetried = originalRequest._retry === true
    const isAuthEndpoint = originalRequest.url?.includes('/auth/login') || originalRequest.url?.includes('/auth/refresh')

    if (is401 && !hasRetried && !isAuthEndpoint) {
      originalRequest._retry = true

      try {
        // Use shared refresh promise to handle parallel 401s
        if (!refreshPromise) {
          refreshPromise = refreshAccessToken()
        }

        const newToken = await refreshPromise

        // Clear the promise after successful refresh
        refreshPromise = null

        // Update the failed request with new token and retry
        originalRequest.headers.Authorization = `Bearer ${newToken}`
        return apiClient(originalRequest)
      } catch (refreshError) {
        // Refresh failed — logout and do not retry
        refreshPromise = null
        useAuthStore.getState().clearAuth()

        // Only redirect once
        if (typeof window !== 'undefined' && window.location.pathname !== '/login') {
          window.location.href = '/login'
        }

        return Promise.reject(refreshError)
      }
    }

    return Promise.reject(error)
  },
)

export type { AxiosError }
