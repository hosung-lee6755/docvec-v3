import { useState } from 'react'
import { useParams } from 'react-router-dom'
import { UserMinus } from 'lucide-react'
import { useInviteProjectMember, useProject, useProjectMembers, useRemoveProjectMember } from '../hooks/useProjects'
import { Alert, Badge, Button, ErrorAlert, IconButton, Spinner } from '../components/ui'
import { InviteMemberForm } from '../components/members/InviteMemberForm'

const ROLE_LABELS: Record<string, string> = { owner: '소유자', editor: '편집자', viewer: '조회자' }

/**
 * 프로젝트 멤버 화면(프로젝트 메뉴의 "멤버"). 예전에는 설정 창 안에 숨어 있어서, 프로젝트를 공유하려던 사람이
 * 컬렉션의 "공유" 단추로 컬렉션 하나만 공유하는 일이 생겼다(2026-12-03). 메뉴로 꺼내고 차이를 적어 둔다.
 */
export default function ProjectMembersPage() {
  const { projectId = '' } = useParams<{ projectId: string }>()
  const { data: project, isLoading: isProjectLoading, isError: isProjectError, error: projectError, refetch: refetchProject } = useProject(projectId || null)
  const { data: memberData, isLoading, isError, error, refetch } = useProjectMembers(projectId)
  const inviteMember = useInviteProjectMember()
  const removeMember = useRemoveProjectMember()
  const [confirmRemoveUserId, setConfirmRemoveUserId] = useState<string | null>(null)

  // 프로젝트를 못 가져왔을 때 빈 화면이 되지 않도록 불러오는 중과 실패를 따로 보여 준다
  if (isProjectLoading) return <Spinner />
  if (isProjectError) {
    return <ErrorAlert error={projectError} message="프로젝트 정보를 불러오지 못했습니다." onRetry={() => refetchProject()} />
  }
  if (!project) return null

  const members = memberData?.items ?? []
  const memberIds = new Set(members.map((m) => m.user_id))

  return (
    <section aria-labelledby="project-members-heading" style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-4)' }}>
      <div>
        <h2 id="project-members-heading" style={{ fontSize: 'var(--text-lg)', margin: '0 0 var(--space-1)' }}>멤버</h2>
        <p style={{ margin: 0, fontSize: 'var(--text-sm)', color: 'var(--color-text-muted)', lineHeight: 1.6 }}>
          여기서 초대한 사람에게는 이 프로젝트가 프로젝트 메뉴에 보이고, 프로젝트의 컬렉션, 문서, 검색, 채팅을 함께 씁니다.
          공유 범위를 따로 제한한 컬렉션은 그 컬렉션에 초대된 사람만 봅니다.
          컬렉션 목록의 "공유" 단추는 그 컬렉션 하나만 공유하므로, 프로젝트를 함께 쓰려면 여기서 초대하세요.
        </p>
      </div>

      {project.is_owner ? (
        <InviteMemberForm
          memberIds={memberIds}
          isPending={inviteMember.isPending}
          onInvite={(email, role) => inviteMember.mutateAsync({ projectId, email, role })}
        />
      ) : (
        <Alert tone="info">멤버 초대와 제거는 프로젝트 소유자만 할 수 있습니다.</Alert>
      )}

      {removeMember.isError && <ErrorAlert error={removeMember.error} message="멤버를 제거하지 못했습니다." />}
      {isError && <ErrorAlert error={error} message="멤버 목록을 불러오지 못했습니다." onRetry={() => refetch()} />}
      {isLoading && <Spinner />}

      {!isLoading && !isError && (
        <div className="ds-table-wrap">
          <table className="ds-table ds-table--compact" aria-label="프로젝트 멤버">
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
                    {m.role !== 'owner' && project.is_owner && (
                      confirmRemoveUserId === m.user_id ? (
                        <span style={{ display: 'inline-flex', gap: 'var(--space-2)', alignItems: 'center', whiteSpace: 'nowrap' }}>
                          <span style={{ fontSize: 'var(--text-xs)', color: 'var(--color-danger)' }}>제거할까요?</span>
                          <Button size="sm" variant="danger" onClick={() => {
                            removeMember.mutate({ projectId, userId: m.user_id })
                            setConfirmRemoveUserId(null)
                          }}>
                            확인
                          </Button>
                          <Button size="sm" variant="ghost" onClick={() => setConfirmRemoveUserId(null)}>취소</Button>
                        </span>
                      ) : (
                        <IconButton label={`${m.username || m.email} 멤버 제거`} tone="danger"
                          onClick={() => setConfirmRemoveUserId(m.user_id)}>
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
      )}
    </section>
  )
}
