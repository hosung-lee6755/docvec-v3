import { describe, it, expect, beforeEach } from 'vitest'
import { syncAuthFromStorageEvent, useAuthStore } from '../store/authStore'

const mockUser = { id: '1', email: 'test@test.com', username: 'test', role: 'editor' }

describe('authStore', () => {
  beforeEach(() => {
    localStorage.clear()
    useAuthStore.setState({ user: null, accessToken: null, isAuthenticated: false })
  })

  it('sets auth correctly', () => {
    useAuthStore.getState().setAuth(mockUser, 'token-123')
    const state = useAuthStore.getState()
    expect(state.isAuthenticated).toBe(true)
    expect(state.user?.email).toBe('test@test.com')
    expect(state.accessToken).toBe('token-123')
  })

  it('clears auth correctly', () => {
    useAuthStore.getState().setAuth(mockUser, 'token-123')
    useAuthStore.getState().clearAuth()
    const state = useAuthStore.getState()
    expect(state.isAuthenticated).toBe(false)
    expect(state.user).toBeNull()
    expect(state.accessToken).toBeNull()
  })

  it('follows a login made in another tab of the same browser', async () => {
    useAuthStore.getState().setAuth({ ...mockUser, role: 'admin' }, 'admin-token')
    const viewer = { id: '2', email: 'viewer@test.com', username: 'viewer', role: 'viewer' }
    localStorage.setItem('docvec-auth', JSON.stringify({ state: { user: viewer, accessToken: 'viewer-token' }, version: 0 }))

    syncAuthFromStorageEvent(new StorageEvent('storage', { key: 'docvec-auth' }))
    await Promise.resolve()

    const state = useAuthStore.getState()
    expect(state.user?.role).toBe('viewer')
    expect(state.accessToken).toBe('viewer-token')
  })

  it('ignores storage changes of other keys', async () => {
    useAuthStore.getState().setAuth(mockUser, 'token-123')

    syncAuthFromStorageEvent(new StorageEvent('storage', { key: 'docvec.sidebar-collapsed' }))
    await Promise.resolve()

    expect(useAuthStore.getState().accessToken).toBe('token-123')
  })
})
