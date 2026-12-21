import { useState } from 'react'
import { useCreateServiceToken } from '../../hooks/useAccessTokens'
import { useCollections } from '../../hooks/useCollections'
import { Alert, Button, ErrorAlert, Field, Input, Modal } from '../ui'
import { CopyButton } from './AccessTokenGuide'

interface ServiceTokenModalProps {
  isOpen: boolean
  onClose: () => void
}

const DEFAULT_EXPIRY_DAYS = 90
const USERS_STATUS_SCOPE = 'users:status'

/**
 * 관리자가 사람 계정이 없는 외부 시스템(예: EviCase)에 줄 읽기 전용 토큰을 발급한다.
 * 범위는 고른 컬렉션뿐이고, 원문은 발급 응답에만 있어 이 창에서 한 번만 보여 준다.
 */
export default function ServiceTokenModal({ isOpen, onClose }: ServiceTokenModalProps) {
  const createToken = useCreateServiceToken()
  const { data: collectionsData, isLoading } = useCollections()
  const [name, setName] = useState('')
  const [days, setDays] = useState(String(DEFAULT_EXPIRY_DAYS))
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set())
  const [canReadUserStatus, setCanReadUserStatus] = useState(false)
  const [issuedToken, setIssuedToken] = useState<string | null>(null)

  const collections = collectionsData?.items ?? []
  const expiresInDays = Number.parseInt(days, 10)
  const canIssue = name.trim() !== '' && selected.size > 0 && expiresInDays >= 1 && !createToken.isPending

  const toggle = (id: string) => {
    setSelected((current) => {
      const next = new Set(current)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const handleClose = () => {
    createToken.reset()
    setName('')
    setDays(String(DEFAULT_EXPIRY_DAYS))
    setSelected(new Set())
    setCanReadUserStatus(false)
    setIssuedToken(null)
    onClose()
  }

  // Esc와 X 버튼으로 닫으면 한 번만 보이는 토큰이 사라진다. 토큰이 화면에 있을 때는 한 번 묻는다.
  const handleDismiss = () => {
    if (issuedToken && !window.confirm('토큰을 아직 전달하지 않았다면 닫기 전에 복사하세요. 닫으면 다시 볼 수 없습니다. 닫을까요?')) return
    handleClose()
  }

  const handleIssue = async () => {
    if (!canIssue) return
    try {
      const issued = await createToken.mutateAsync({
        name: name.trim(),
        expires_in_days: expiresInDays,
        collection_ids: [...selected],
        scopes: canReadUserStatus ? [USERS_STATUS_SCOPE] : [],
      })
      setIssuedToken(issued.token)
    } catch {
      // 실패 원인은 아래 알림이 보여 준다
    }
  }

  const footer = issuedToken ? (
    <Button variant="primary" onClick={handleClose}>전달했습니다, 닫기</Button>
  ) : (
    <>
      <Button variant="ghost" onClick={handleClose}>취소</Button>
      <Button variant="primary" disabled={!canIssue} onClick={handleIssue}>
        {createToken.isPending ? '발급 중...' : '발급'}
      </Button>
    </>
  )

  return (
    <Modal isOpen={isOpen} title="서비스 토큰 발급" onClose={handleDismiss} footer={footer} isDismissible={false}>
      {issuedToken ? (
        <div className="user-account-secret">
          <Alert tone="warning">
            이 토큰은 지금 한 번만 보입니다. 창을 닫기 전에 연결할 시스템에 전달하세요. 잃어버리면 회수하고 새로 발급해야 합니다.
          </Alert>
          <div className="user-account-secret__row">
            <code className="user-account-secret__value" aria-label="서비스 토큰 원문">{issuedToken}</code>
            <CopyButton text={issuedToken} label="서비스 토큰 복사" />
          </div>
        </div>
      ) : (
        <div className="user-account-form">
          <Alert tone="info">
            서비스 토큰은 읽기 전용입니다. 고른 컬렉션의 문서만 검색하고 읽을 수 있으며, 질문 답변(ask)은 쓸 수 없습니다.
            토큰은 발급한 관리자의 권한 안에서 움직이므로, 이 관리자 계정이 비활성이 되면 토큰도 멈춥니다.
          </Alert>
          <Field label="토큰 이름" hint="어느 시스템에 주는 토큰인지 알아볼 수 있게 적으세요. 예: EviCase 연동">
            {(id) => <Input id={id} value={name} maxLength={100} onChange={(e) => setName(e.target.value)} />}
          </Field>
          <Field label="유효 기간(일)">
            {(id) => (
              <Input id={id} type="number" min={1} value={days} onChange={(e) => setDays(e.target.value)} />
            )}
          </Field>
          <fieldset className="user-account-form__group">
            <legend>읽을 수 있는 컬렉션</legend>
            {isLoading && <p className="user-settings__muted">컬렉션을 불러오는 중입니다.</p>}
            {!isLoading && collections.length === 0 && (
              <p className="user-settings__muted">볼 수 있는 컬렉션이 없습니다.</p>
            )}
            {collections.map((c) => (
              <label key={c.id} style={{ display: 'flex', gap: 'var(--space-2)', alignItems: 'center' }}>
                <input type="checkbox" checked={selected.has(c.id)} onChange={() => toggle(c.id)} />
                {c.name}
              </label>
            ))}
          </fieldset>
          <fieldset className="user-account-form__group">
            <legend>추가 권한</legend>
            <label style={{ display: 'flex', gap: 'var(--space-2)', alignItems: 'center' }}>
              <input
                type="checkbox"
                checked={canReadUserStatus}
                onChange={(e) => setCanReadUserStatus(e.target.checked)}
              />
              사용자 계정 상태 조회(users:status)
            </label>
            <p className="user-settings__muted">
              켜면 이 토큰으로 계정 id 목록의 활성 여부만 물을 수 있습니다. 이름이나 이메일은 나가지 않습니다.
            </p>
          </fieldset>
          {createToken.isError && <ErrorAlert error={createToken.error} message="서비스 토큰을 발급하지 못했습니다." />}
        </div>
      )}
    </Modal>
  )
}
