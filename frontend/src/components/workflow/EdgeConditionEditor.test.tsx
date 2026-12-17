import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import EdgeConditionEditor, { buildCondition, parseCondition } from './EdgeConditionEditor'

function setup(condition: Record<string, unknown> | null = null, isReadOnly = false) {
  const onChange = vi.fn()
  render(<EdgeConditionEditor condition={condition} isReadOnly={isReadOnly} onChange={onChange} />)
  return onChange
}

const lastCall = (onChange: ReturnType<typeof vi.fn>) => onChange.mock.calls[onChange.mock.calls.length - 1][0]

describe('buildCondition', () => {
  it('has no condition until an output field is named', () => {
    expect(buildCondition('', 'true', '')).toBeNull()
    expect(buildCondition('   ', 'true', '')).toBeNull()
  })

  it('keeps the JSON type the server compares with ==, so true is not "true" and 3 is not "3"', () => {
    expect(buildCondition('ok', 'true', '')).toEqual({ output_field: 'ok', equals: true })
    expect(buildCondition('ok', 'false', '')).toEqual({ output_field: 'ok', equals: false })
    expect(buildCondition('level', 'number', '3')).toEqual({ output_field: 'level', equals: 3 })
    expect(buildCondition('kind', 'string', '3')).toEqual({ output_field: 'kind', equals: '3' })
  })

  it('treats a half-typed number as no condition instead of sending a wrong one', () => {
    expect(buildCondition('level', 'number', '')).toBeNull()
    expect(buildCondition('level', 'number', 'abc')).toBeNull()
  })
})

describe('parseCondition', () => {
  it('reads a saved condition back into the form fields', () => {
    expect(parseCondition({ output_field: 'ok', equals: false })).toEqual({ field: 'ok', kind: 'false', text: '' })
    expect(parseCondition({ output_field: 'level', equals: 3 })).toEqual({ field: 'level', kind: 'number', text: '3' })
    expect(parseCondition({ output_field: 'kind', equals: 'a' })).toEqual({ field: 'kind', kind: 'string', text: 'a' })
    expect(parseCondition(null)).toEqual({ field: '', kind: 'true', text: '' })
  })
})

describe('EdgeConditionEditor', () => {
  it('explains that an empty condition always follows the connection', () => {
    setup()
    expect(screen.getByText(/조건을 비워 두면 항상 이 연결을 따라갑니다/)).toBeInTheDocument()
  })

  it('reports a condition once the output field is typed, defaulting to true', () => {
    const onChange = setup()

    fireEvent.change(screen.getByLabelText('출력 필드'), { target: { value: 'is_valid' } })

    expect(lastCall(onChange)).toEqual({ output_field: 'is_valid', equals: true })
  })

  it('sends a real number when the value kind is number', () => {
    const onChange = setup({ output_field: 'level', equals: true })

    fireEvent.change(screen.getByLabelText('값 종류'), { target: { value: 'number' } })
    fireEvent.change(screen.getByLabelText('일치할 값'), { target: { value: '3' } })

    expect(lastCall(onChange)).toEqual({ output_field: 'level', equals: 3 })
  })

  it('does not silently turn a half-edited condition into "always follow"', () => {
    const onChange = setup({ output_field: 'level', equals: true })

    fireEvent.change(screen.getByLabelText('값 종류'), { target: { value: 'number' } })

    // 숫자 칸이 비어 있는 동안 "조건 없음"을 알리면, 저장했을 때 그 연결이 항상 따라가는 연결로 바뀐다
    expect(onChange).not.toHaveBeenCalled()
    expect(screen.getByText(/아직 적용되지 않았습니다/)).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('일치할 값'), { target: { value: '3' } })

    expect(lastCall(onChange)).toEqual({ output_field: 'level', equals: 3 })
    expect(screen.queryByText(/아직 적용되지 않았습니다/)).not.toBeInTheDocument()
  })

  it('prefills from a saved condition', () => {
    setup({ output_field: 'is_valid', equals: false })

    expect(screen.getByLabelText('출력 필드')).toHaveValue('is_valid')
    expect(screen.getByLabelText('값 종류')).toHaveValue('false')
  })

  it('clears the condition with one button', () => {
    const onChange = setup({ output_field: 'is_valid', equals: true })

    fireEvent.click(screen.getByRole('button', { name: '조건 지우기' }))

    expect(onChange).toHaveBeenCalledWith(null)
    expect(screen.getByLabelText('출력 필드')).toHaveValue('')
  })

  it('cannot be edited in a published (read-only) version', () => {
    setup({ output_field: 'is_valid', equals: true }, true)

    expect(screen.getByLabelText('출력 필드')).toBeDisabled()
    expect(screen.getByLabelText('값 종류')).toBeDisabled()
    expect(screen.queryByRole('button', { name: '조건 지우기' })).not.toBeInTheDocument()
  })
})
