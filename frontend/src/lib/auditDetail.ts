function formatValue(value: unknown): string {
  if (value === null || value === undefined) return '없음'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

/**
 * 감사 로그의 상세(JSON)를 한 줄의 읽기 쉬운 문장으로 바꾼다.
 * 한 단계 안의 값은 `이름: 값`으로 풀고, 더 깊은 값은 한 줄짜리 JSON으로 둔다.
 */
export function describeAuditDetail(detail: Record<string, unknown> | null): string {
  const entries = Object.entries(detail ?? {})
  if (entries.length === 0) return '-'
  return entries.map(([key, value]) => `${key}: ${formatValue(value)}`).join(' · ')
}
