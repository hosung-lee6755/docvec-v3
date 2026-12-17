import { describe, it, expect } from 'vitest'
import { runStatusBadge } from './runStatus'

describe('runStatusBadge', () => {
  it('labels every status the backend can send in Korean', () => {
    const statuses = ['QUEUED', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED', 'PENDING', 'SKIPPED', 'WAITING_REVIEW']
    for (const status of statuses) {
      expect(runStatusBadge(status).label).not.toBe(status)
    }
  })

  it('shows a waiting-review run as a warning so reviewers notice it', () => {
    expect(runStatusBadge('WAITING_REVIEW')).toEqual({ label: '검토 대기', tone: 'warning' })
  })

  it('shows a skipped step as neutral, not as a failure', () => {
    expect(runStatusBadge('SKIPPED')).toEqual({ label: '건너뜀', tone: 'neutral' })
  })

  it('falls back to the raw value for a status it does not know', () => {
    expect(runStatusBadge('SOMETHING_NEW')).toEqual({ label: 'SOMETHING_NEW', tone: 'neutral' })
  })
})
