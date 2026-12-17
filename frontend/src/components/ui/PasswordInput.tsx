import { forwardRef, useState } from 'react'
import { Eye, EyeOff } from 'lucide-react'
import { Input } from './Field'
import type { InputProps } from './Field'

export type PasswordInputProps = Omit<InputProps, 'type'>

/**
 * 입력한 글자를 잠깐 보이게 할 수 있는 비밀번호 칸. 오타를 확인하고 다시 가릴 수 있다.
 * 보기 단추는 양식 제출과 무관하므로 type="button"이고, 누르는 동안 입력 칸의 초점과 커서 위치를 지킨다.
 */
export const PasswordInput = forwardRef<HTMLInputElement, PasswordInputProps>(function PasswordInput(
  { className, disabled, ...rest },
  ref,
) {
  const [isVisible, setIsVisible] = useState(false)
  const label = isVisible ? '비밀번호 숨기기' : '비밀번호 보기'
  return (
    <span className="ds-password">
      <Input
        ref={ref}
        type={isVisible ? 'text' : 'password'}
        className={['ds-password__input', className ?? ''].filter(Boolean).join(' ')}
        disabled={disabled}
        autoCapitalize="off"
        autoCorrect="off"
        spellCheck={false}
        {...rest}
      />
      <button
        type="button"
        className="ds-password__toggle"
        aria-label={label}
        aria-pressed={isVisible}
        title={label}
        disabled={disabled}
        // 단추를 눌러도 입력 칸이 초점을 잃지 않게 한다
        onMouseDown={(e) => e.preventDefault()}
        onClick={() => setIsVisible((v) => !v)}
      >
        {isVisible ? <EyeOff size={16} aria-hidden="true" /> : <Eye size={16} aria-hidden="true" />}
      </button>
    </span>
  )
})
