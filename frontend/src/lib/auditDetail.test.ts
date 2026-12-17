import { describe, it, expect } from 'vitest'
import { describeAuditDetail } from './auditDetail'

describe('describeAuditDetail', () => {
  it('shows a dash when there is nothing to say', () => {
    expect(describeAuditDetail(null)).toBe('-')
    expect(describeAuditDetail({})).toBe('-')
  })

  it('turns flat fields into readable key-value pairs instead of raw JSON', () => {
    expect(describeAuditDetail({ name: 'EviCase 연동', rows: 120 })).toBe('name: EviCase 연동 · rows: 120')
  })

  it('keeps nested values on one line as compact JSON', () => {
    expect(describeAuditDetail({ status: 'success', counts: { added: 0, removed: 2 } }))
      .toBe('status: success · counts: {"added":0,"removed":2}')
  })

  it('writes booleans and missing values plainly', () => {
    expect(describeAuditDetail({ truncated: false, reason: null })).toBe('truncated: false · reason: 없음')
  })
})
