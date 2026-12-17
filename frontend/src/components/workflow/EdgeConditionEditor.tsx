import { useState } from 'react'
import { Button, Field, Input, Select } from '../ui'

export type ConditionValueKind = 'true' | 'false' | 'string' | 'number'

interface ConditionFields {
  field: string
  kind: ConditionValueKind
  text: string
}

const KIND_LABELS: Record<ConditionValueKind, string> = {
  true: '참(true)',
  false: '거짓(false)',
  string: '글자',
  number: '숫자',
}

/**
 * 폼 입력값을 서버가 읽는 조건으로 바꾼다. 서버는 `출력[필드] == equals`로 비교하므로
 * true와 "true", 3과 "3"은 다른 값이다. 그래서 값 종류를 따로 고른다.
 * 필드가 비었거나 숫자가 덜 입력됐으면 조건 없음(null)이다.
 */
export function buildCondition(field: string, kind: ConditionValueKind, text: string): Record<string, unknown> | null {
  const name = field.trim()
  if (!name) return null
  if (kind === 'true') return { output_field: name, equals: true }
  if (kind === 'false') return { output_field: name, equals: false }
  if (kind === 'string') return { output_field: name, equals: text }
  const trimmed = text.trim()
  if (trimmed === '' || Number.isNaN(Number(trimmed))) return null
  return { output_field: name, equals: Number(trimmed) }
}

export function parseCondition(condition: Record<string, unknown> | null): ConditionFields {
  if (!condition) return { field: '', kind: 'true', text: '' }
  const field = typeof condition.output_field === 'string' ? condition.output_field : ''
  const { equals } = condition
  if (equals === true) return { field, kind: 'true', text: '' }
  if (equals === false) return { field, kind: 'false', text: '' }
  if (typeof equals === 'number') return { field, kind: 'number', text: String(equals) }
  return { field, kind: 'string', text: equals === undefined || equals === null ? '' : String(equals) }
}

interface EdgeConditionEditorProps {
  condition: Record<string, unknown> | null
  isReadOnly: boolean
  onChange: (condition: Record<string, unknown> | null) => void
}

/** 분기 조건. 연결(엣지)을 고르면 나타나며, 비워 두면 그 연결은 항상 따라간다. 연결이 바뀌면 부모가 key로 새로 그린다. */
export default function EdgeConditionEditor({ condition, isReadOnly, onChange }: EdgeConditionEditorProps) {
  const [fields, setFields] = useState<ConditionFields>(() => parseCondition(condition))

  const update = (next: Partial<ConditionFields>) => {
    const merged = { ...fields, ...next }
    setFields(merged)
    onChange(buildCondition(merged.field, merged.kind, merged.text))
  }

  const handleClear = () => {
    setFields({ field: '', kind: 'true', text: '' })
    onChange(null)
  }

  const needsText = fields.kind === 'string' || fields.kind === 'number'

  return (
    <div className="pipeline-editor__edge-condition">
      <p className="user-settings__muted">
        조건을 비워 두면 항상 이 연결을 따라갑니다. 조건을 두면 앞 단계 출력의 해당 필드가 아래 값과 같을 때만 이 연결을 따라갑니다.
      </p>
      <Field label="출력 필드" hint="앞 단계가 내놓는 항목의 이름입니다. 예: is_valid">
        {(id) => (
          <Input id={id} value={fields.field} disabled={isReadOnly} onChange={(e) => update({ field: e.target.value })} />
        )}
      </Field>
      <Field label="값 종류">
        {(id) => (
          <Select id={id} value={fields.kind} disabled={isReadOnly}
            onChange={(e) => update({ kind: e.target.value as ConditionValueKind })}>
            {(Object.keys(KIND_LABELS) as ConditionValueKind[]).map((kind) => (
              <option key={kind} value={kind}>{KIND_LABELS[kind]}</option>
            ))}
          </Select>
        )}
      </Field>
      {needsText && (
        <Field label="일치할 값">
          {(id) => (
            <Input id={id} value={fields.text} disabled={isReadOnly}
              inputMode={fields.kind === 'number' ? 'decimal' : 'text'}
              onChange={(e) => update({ text: e.target.value })} />
          )}
        </Field>
      )}
      {!isReadOnly && (fields.field !== '' || condition !== null) && (
        <Button variant="ghost" size="sm" onClick={handleClear}>조건 지우기</Button>
      )}
    </div>
  )
}
