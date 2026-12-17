import { useEffect, useId, useState } from 'react'
import type { KeyboardEvent } from 'react'
import { Loader2, Search, X } from 'lucide-react'
import { PEOPLE_SEARCH_MIN_LENGTH, usePeopleSearch } from '../../hooks/useUsers'
import type { Person } from '../../hooks/useUsers'
import { IconButton } from '../ui'

const SEARCH_DELAY_MS = 250

type Props = {
  /** 고른 사람. 없으면 찾기 칸을 보인다 */
  value: Person | null
  onChange: (person: Person | null) => void
  /** 이미 멤버인 사람. 목록에는 보이되 고를 수 없다 */
  memberIds?: ReadonlySet<string>
  label?: string
  disabled?: boolean
}

/** 소속과 그룹을 한 줄로 보인다. 둘 다 없으면 빈 문자열 */
function describeAffiliation(person: Pick<Person, 'department' | 'groups'>): string {
  const parts = [person.department, ...person.groups].filter((v): v is string => Boolean(v && v.trim()))
  return [...new Set(parts)].join(', ')
}

function useDelayedValue(value: string): string {
  const [delayed, setDelayed] = useState(value)
  useEffect(() => {
    const timer = setTimeout(() => setDelayed(value), SEARCH_DELAY_MS)
    return () => clearTimeout(timer)
  }, [value])
  return delayed
}

function PersonLines({ person }: { person: Person }) {
  const affiliation = describeAffiliation(person)
  return (
    <>
      <span className="ds-person-picker__name">{person.username}</span>
      <span className="ds-person-picker__meta">
        {affiliation ? `${affiliation} · ${person.email}` : `소속 정보 없음 · ${person.email}`}
      </span>
    </>
  )
}

/**
 * 초대할 사람을 이름, 이메일, 소속으로 찾아 고르는 칸. 이메일을 직접 치면 오타나 다른 사람을 초대해도 알 수 없어서,
 * 찾은 사람의 이름과 소속을 확인하고 고르게 한다(2026-12-03).
 */
export function PersonPicker({ value, onChange, memberIds, label = '초대할 사람 찾기', disabled }: Props) {
  const listId = useId()
  const [query, setQuery] = useState('')
  const [isOpen, setIsOpen] = useState(false)
  const [activeIndex, setActiveIndex] = useState(0)
  const delayedQuery = useDelayedValue(query)
  const search = usePeopleSearch(delayedQuery)
  const people = search.data ?? []
  const isTooShort = query.trim().length < PEOPLE_SEARCH_MIN_LENGTH
  const isWaiting = !isTooShort && (delayedQuery !== query || search.isFetching)
  const isMember = (person: Person) => memberIds?.has(person.id) ?? false

  if (value) {
    return (
      <div className="ds-person-picker">
        <div className="ds-person-picker__chosen">
          <span className="ds-person-picker__chosen-text"><PersonLines person={value} /></span>
          <IconButton label={`${value.username} 선택 취소`} disabled={disabled} onClick={() => onChange(null)}>
            <X size={14} aria-hidden="true" />
          </IconButton>
        </div>
      </div>
    )
  }

  const choose = (person: Person | undefined) => {
    if (!person || isMember(person)) return
    onChange(person)
    setQuery('')
    setIsOpen(false)
  }

  const handleKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault()
      setIsOpen(true)
      if (people.length === 0) return
      const step = e.key === 'ArrowDown' ? 1 : -1
      setActiveIndex((i) => (i + step + people.length) % people.length)
    } else if (e.key === 'Enter') {
      // 목록이 열려 있으면 양식을 제출하지 않고 사람을 고른다
      if (isOpen && people.length > 0) {
        e.preventDefault()
        choose(people[activeIndex])
      }
    } else if (e.key === 'Escape') {
      setIsOpen(false)
    }
  }

  const showList = isOpen && query.trim().length > 0
  const activeId = showList && people[activeIndex] ? `${listId}-${people[activeIndex].id}` : undefined

  return (
    <div className="ds-person-picker">
      <label className="ds-search" style={{ width: '100%' }}>
        {isWaiting
          ? <Loader2 size={14} aria-hidden="true" style={{ animation: 'spin 1s linear infinite' }} />
          : <Search size={14} aria-hidden="true" />}
        <input
          type="search"
          role="combobox"
          aria-label={label}
          aria-autocomplete="list"
          aria-expanded={showList}
          aria-controls={listId}
          aria-activedescendant={activeId}
          autoComplete="off"
          placeholder="이름, 이메일, 소속으로 찾기"
          value={query}
          disabled={disabled}
          onChange={(e) => { setQuery(e.target.value); setActiveIndex(0); setIsOpen(true) }}
          onFocus={() => setIsOpen(true)}
          onBlur={() => setIsOpen(false)}
          onKeyDown={handleKeyDown}
        />
      </label>
      {showList && (
        <ul id={listId} role="listbox" aria-label="찾은 사람" className="ds-person-picker__list"
          // 목록을 누를 때 입력 칸이 초점을 잃어 목록이 먼저 닫히지 않게 한다
          onMouseDown={(e) => e.preventDefault()}>
          {isTooShort && <li className="ds-person-picker__note">{PEOPLE_SEARCH_MIN_LENGTH}자 이상 입력하면 찾습니다.</li>}
          {!isTooShort && search.isError && (
            <li className="ds-person-picker__note" role="alert">사람을 찾지 못했습니다. 잠시 뒤 다시 입력하세요.</li>
          )}
          {!isTooShort && !isWaiting && !search.isError && people.length === 0 && (
            <li className="ds-person-picker__note">찾는 사람이 없습니다. 이름이나 이메일을 다시 확인하세요.</li>
          )}
          {!isTooShort && people.map((person, index) => {
            const member = isMember(person)
            return (
              <li
                key={person.id}
                id={`${listId}-${person.id}`}
                role="option"
                aria-selected={index === activeIndex}
                aria-disabled={member}
                className="ds-person-picker__option"
                onMouseEnter={() => setActiveIndex(index)}
                onClick={() => choose(person)}
              >
                <PersonLines person={person} />
                {member && <span className="ds-person-picker__meta">이미 멤버입니다</span>}
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}
