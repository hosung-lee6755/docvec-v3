import { useState } from 'react'
import { UserMinus } from 'lucide-react'
import type { Collection } from '../../hooks/useCollections'
import {
  useCollectionMembers,
  useInviteMember,
  useRemoveMember,
  useUpdateCollection,
} from '../../hooks/useCollections'
import { Link } from 'react-router-dom'
import { Alert, Badge, Button, ErrorAlert, IconButton, Modal, Spinner } from '../ui'
import { InviteMemberForm } from '../members/InviteMemberForm'

const ROLE_LABELS: Record<string, string> = { owner: '소유자', editor: '편집자', viewer: '조회자' }

interface CollectionShareModalProps {
  collection: Collection
  onClose: () => void
}

function MemberRows({ collectionId }: { collectionId: string }) {
  const { data: memberData, isLoading: membersLoading } = useCollectionMembers(collectionId)
  const removeMember = useRemoveMember()
  const [confirmRemoveUserId, setConfirmRemoveUserId] = useState<string | null>(null)
  const members = memberData?.items ?? []

  if (membersLoading) {
    return <div style={{ display: 'flex', justifyContent: 'center', padding: 'var(--space-4)' }}><Spinner /></div>
  }
  if (members.length <= 1) {
    return (
      <p style={{
        margin: 0, padding: 'var(--space-4)', textAlign: 'center', fontSize: 'var(--text-sm)',
        color: 'var(--color-text-muted)', background: 'var(--color-surface-subtle)', borderRadius: 'var(--radius-md)',
      }}>
        아직 초대한 멤버가 없습니다. 위에서 사람을 찾아 초대해 보세요.
      </p>
    )
  }
  return (
    <div className="ds-table-wrap">
      {removeMember.isError && <ErrorAlert error={removeMember.error} message="멤버를 제거하지 못했습니다." />}
      <table className="ds-table ds-table--compact" aria-label="컬렉션 멤버">
        <thead>
          <tr>
            <th scope="col">사용자</th>
            <th scope="col">권한</th>
            <th scope="col"><span className="sr-only">작업</span></th>
          </tr>
        </thead>
        <tbody>
          {members.map((m) => (
            <tr key={m.user_id}>
              <td>
                {m.username || m.email}
                <span className="ds-cell-sub">{m.department ? `${m.department} · ${m.email}` : m.email}</span>
              </td>
              <td><Badge tone="info">{ROLE_LABELS[m.role] ?? m.role}</Badge></td>
              <td>
                {m.role !== 'owner' && (
                  confirmRemoveUserId === m.user_id ? (
                    <span style={{ display: 'inline-flex', gap: 'var(--space-2)', alignItems: 'center', whiteSpace: 'nowrap' }}>
                      <span style={{ fontSize: 'var(--text-xs)', color: 'var(--color-danger)' }}>제거할까요?</span>
                      <Button size="sm" variant="danger" disabled={removeMember.isPending} onClick={async () => {
                        try {
                          await removeMember.mutateAsync({ collectionId, userId: m.user_id })
                          setConfirmRemoveUserId(null)
                        } catch {
                          // 실패 원인은 표 위 알림이 보여 준다
                        }
                      }}>
                        확인
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => setConfirmRemoveUserId(null)}>취소</Button>
                    </span>
                  ) : (
                    <IconButton label="멤버 제거" tone="danger" onClick={() => setConfirmRemoveUserId(m.user_id)}>
                      <UserMinus size={16} aria-hidden="true" />
                    </IconButton>
                  )
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/**
 * 프로젝트에 속한 컬렉션의 공유 창 맨 위 안내. 여기서 초대하면 컬렉션 하나만 공유되고 프로젝트는 보이지 않는데,
 * 프로젝트를 공유한 것으로 오해한 일이 있었다(2026-12-03). 프로젝트 멤버 화면으로 바로 갈 수 있게 한다.
 */
function ProjectShareNotice({ collectionName, projectId, projectName, onNavigate }: {
  collectionName: string
  projectId: string
  projectName: string | null
  onNavigate: () => void
}) {
  const project = projectName ? `프로젝트 '${projectName}'` : '프로젝트'
  return (
    <Alert tone="info">
      <p style={{ margin: 0 }}>
        이 창은 컬렉션 &apos;{collectionName}&apos;만 공유합니다. 여기서 초대한 사람에게는 {project}가 보이지 않고,
        이 컬렉션만 컬렉션 메뉴에 보입니다. {project} 전체를 함께 쓰려면 프로젝트 멤버로 초대하세요.
      </p>
      <Link
        to={`/projects/${projectId}/members`}
        onClick={onNavigate}
        style={{ display: 'inline-block', marginTop: 'var(--space-2)', fontWeight: 600 }}
      >
        프로젝트 멤버 화면으로 가기
      </Link>
    </Alert>
  )
}

/** 컬렉션 공유 창. 열릴 때마다 새로 마운트되어 초대 입력과 메시지가 초기화된다. */
export function CollectionShareModal({ collection, onClose }: CollectionShareModalProps) {
  const updateCollection = useUpdateCollection()
  const inviteMember = useInviteMember()
  const { data: memberData } = useCollectionMembers(collection.id)
  const memberIds = new Set((memberData?.items ?? []).map((m) => m.user_id))
  const [shareRestrict, setShareRestrict] = useState(collection.restrict_to_members)

  const handleToggleRestrict = async () => {
    const next = !shareRestrict
    try {
      await updateCollection.mutateAsync({ id: collection.id, name: collection.name, restrict_to_members: next })
      setShareRestrict(next)
    } catch {
      // 실패 원인은 체크 상자 아래 알림이 보여 준다
    }
  }

  return (
    <Modal
      isOpen
      size="md"
      isDismissible={false}
      title={`컬렉션 공유: ${collection.name}`}
      onClose={onClose}
      footer={<Button variant="secondary" onClick={onClose}>닫기</Button>}
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-5)' }}>
        {collection.project_id && (
          <ProjectShareNotice
            collectionName={collection.name}
            projectId={collection.project_id}
            projectName={collection.project_name}
            onNavigate={onClose}
          />
        )}

        {collection.project_id && (
          <label style={{
            display: 'flex', alignItems: 'flex-start', gap: 'var(--space-3)', padding: 'var(--space-3)',
            background: 'var(--color-surface-subtle)', border: '1px solid var(--color-border)', borderRadius: 'var(--radius-md)',
            fontSize: 'var(--text-sm)', lineHeight: 1.5, cursor: 'pointer',
          }}>
            <input
              type="checkbox"
              id="restrict_to_members"
              checked={shareRestrict}
              onChange={handleToggleRestrict}
              disabled={updateCollection.isPending}
              style={{ marginTop: 3, flexShrink: 0 }}
            />
            <span>
              <strong>이 컬렉션만 별도로 공유 범위 제한</strong>
              <br />
              <span style={{ color: 'var(--color-text-muted)' }}>
                켜면 프로젝트 멤버 전체 자동 접근이 꺼지고, 아래에서 초대한 멤버만 접근할 수 있습니다.
                (프로젝트 전체 인원 중 일부를 제외하고 싶을 때 사용)
              </span>
            </span>
          </label>
        )}

        {updateCollection.isError && <ErrorAlert error={updateCollection.error} message="공유 범위를 바꾸지 못했습니다." />}

        <section style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-2)' }}>
          <h3 style={{ fontSize: 'var(--text-sm)', fontWeight: 600, margin: 0 }}>이 컬렉션에 초대</h3>
          <InviteMemberForm
            memberIds={memberIds}
            isPending={inviteMember.isPending}
            onInvite={(email, role) => inviteMember.mutateAsync({ collectionId: collection.id, email, role })}
          />
          <p style={{ margin: 0, fontSize: 'var(--text-xs)', color: 'var(--color-text-muted)', lineHeight: 1.6 }}>
            <strong>조회자</strong>는 문서를 찾아 읽을 수 있고, <strong>편집자</strong>는 문서를 올릴 수도 있습니다.
            컬렉션 삭제, 설정 변경, 멤버 관리는 소유자만 할 수 있습니다.
          </p>
        </section>

        <section style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-2)' }}>
          <h3 style={{ fontSize: 'var(--text-sm)', fontWeight: 600, margin: 0 }}>멤버</h3>
          <MemberRows collectionId={collection.id} />
        </section>
      </div>
    </Modal>
  )
}
