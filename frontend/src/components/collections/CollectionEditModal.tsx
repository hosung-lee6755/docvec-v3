import { useMemo, useState } from 'react'
import { Loader2 } from 'lucide-react'
import {
  useReprocessCollection,
  useReprocessCollectionFromStart,
  useUpdateCollection,
  type Collection,
} from '../../hooks/useCollections'
import { useWorkflowGraph, useWorkflowVersions, useWorkflows, type WorkflowGraph } from '../../hooks/useWorkflows'
import { getBlockMeta } from '../../lib/workflowBlocks'
import { apiClient } from '../../lib/apiClient'
import { SECURITY_LEVELS, SECURITY_LEVEL_LABELS } from '../../hooks/useAccess'
import type { SecurityLevel } from '../../hooks/useDocumentMetadata'
import type { DocumentType } from '../../lib/documentTypes'
import { DocumentTypeField } from '../documents/DocumentTypeField'
import { Alert, Button, ErrorAlert, Field, Input, Modal, Select, Textarea } from '../ui'
import { ANALYSIS_WORKFLOW_HINT } from '../../lib/analysisOutputs'
import { projectChangeNotice, workflowsForProject } from '../../lib/workflowScope'
import { AnalysisOutputsNotice } from './AnalysisOutputsNotice'
import { SearchSettingsSection } from './SearchSettingsSection'
import type { ProjectOption } from './CollectionCreateModal'

// 그래프의 블록 체인을 진입 블록에서부터 첫 번째 나가는 에지를 따라가며 한 줄로
// 요약 — "문서 처리" 섹션이 보여줄 미리보기용 단순화(분기가 있는 그래프는 첫 갈래만 보여준다).
function buildBlockChainPreview(graph: WorkflowGraph): string {
  const hasIncoming = new Set(graph.edges.map((e) => e.to_block_id))
  const outgoing = new Map(graph.edges.map((e) => [e.from_block_id, e.to_block_id]))
  const entry = graph.blocks.find((b) => !hasIncoming.has(b.id))
  if (!entry) return graph.blocks.map((b) => getBlockMeta(b.block_type).label).join(' → ')

  const chain: string[] = []
  let current: typeof entry | undefined = entry
  const visited = new Set<string>()
  while (current && !visited.has(current.id)) {
    chain.push(getBlockMeta(current.block_type).label)
    visited.add(current.id)
    const nextId = outgoing.get(current.id)
    current = nextId ? graph.blocks.find((b) => b.id === nextId) : undefined
  }
  return chain.join(' → ')
}

type VersionMode = 'latest' | 'pinned'
interface VersionOption {
  id: string
  version_number: number
}

interface VersionPickerProps {
  idPrefix: string
  mode: VersionMode
  onModeChange: (mode: VersionMode) => void
  versionNumber: number | null
  onVersionChange: (versionNumber: number | null) => void
  versions: VersionOption[]
}

/** 워크플로우 버전 고정 선택. 항상 최신 발행 버전을 쓰거나 특정 버전에 고정한다. */
function VersionPicker({ idPrefix, mode, onModeChange, versionNumber, onVersionChange, versions }: VersionPickerProps) {
  return (
    <div role="radiogroup" aria-label="버전" style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-2)', fontSize: 'var(--text-sm)' }}>
      <label style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
        <input
          type="radio"
          id={`${idPrefix}_version_mode_latest`}
          name={`${idPrefix}_version_mode`}
          checked={mode === 'latest'}
          onChange={() => { onModeChange('latest'); onVersionChange(null) }}
        />
        항상 최신 발행 버전
      </label>
      <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', flexWrap: 'wrap' }}>
        <label style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
          <input
            type="radio"
            id={`${idPrefix}_version_mode_pinned`}
            name={`${idPrefix}_version_mode`}
            checked={mode === 'pinned'}
            onChange={() => onModeChange('pinned')}
          />
          버전 고정
        </label>
        {mode === 'pinned' && (
          <Select
            aria-label="고정할 버전"
            controlSize="sm"
            style={{ width: 'auto' }}
            value={versionNumber ?? ''}
            onChange={(e) => onVersionChange(e.target.value ? Number(e.target.value) : null)}
          >
            <option value="">선택</option>
            {versions.map((v) => (
              <option key={v.id} value={v.version_number}>v{v.version_number}</option>
            ))}
          </Select>
        )}
      </div>
    </div>
  )
}

const FORM_ID = 'collection-edit-form'

type ReprocessKind = 'full' | 'chunks'

interface CollectionEditModalProps {
  collection: Collection
  projects: ProjectOption[]
  routeProjectId: string | undefined
  onClose: () => void
}

/** 컬렉션 수정 창. 열릴 때마다 현재 컬렉션 값으로 새로 마운트된다. */
export function CollectionEditModal({ collection, projects, routeProjectId, onClose }: CollectionEditModalProps) {
  const updateCollection = useUpdateCollection()
  const reprocessCollection = useReprocessCollection()
  const reprocessFromStart = useReprocessCollectionFromStart()
  const [reprocessResult, setReprocessResult] = useState<string | null>(null)
  // 어느 재처리를 확인 중인지: 청크·임베딩만(chunks) 또는 추출부터(full)
  const [reprocessConfirming, setReprocessConfirming] = useState<ReprocessKind | null>(null)
  const [isExporting, setIsExporting] = useState(false)

  const [name, setName] = useState(collection.name)
  const [description, setDescription] = useState(collection.description ?? '')
  const [securityLevel, setSecurityLevel] = useState<'' | SecurityLevel>(collection.default_security_level ?? '')
  const [documentType, setDocumentType] = useState<string>(collection.default_document_type ?? '')
  const [projectId, setProjectId] = useState(collection.project_id ?? '')
  const [isNameMissing, setIsNameMissing] = useState(false)
  const [workflowId, setWorkflowId] = useState(collection.default_workflow_id ?? '')
  const [versionMode, setVersionMode] = useState<VersionMode>(collection.default_workflow_version != null ? 'pinned' : 'latest')
  const [versionNumber, setVersionNumber] = useState<number | null>(collection.default_workflow_version)
  // '' = 자동 분석 없음 — default_analysis_workflow_id가 null일 때의 의미.
  const [analysisWorkflowId, setAnalysisWorkflowId] = useState(collection.default_analysis_workflow_id ?? '')
  const [analysisVersionMode, setAnalysisVersionMode] = useState<VersionMode>(
    collection.default_analysis_workflow_version != null ? 'pinned' : 'latest',
  )
  const [analysisVersionNumber, setAnalysisVersionNumber] = useState<number | null>(collection.default_analysis_workflow_version)

  // 선택지는 지금 고른 프로젝트의 워크플로우뿐이다(workflowsForProject). 개인(프로젝트 없는) 컬렉션은
  // "표준 (시스템 기본값)" 선택지만 쓴다. 예전에는 개인 컬렉션이 프로젝트 지정 없는 목록을 불러와
  // 모든 프로젝트의 워크플로우가 보였다.
  const { data: projectPreprocessWorkflows } = useWorkflows(projectId || null, 'PREPROCESS')
  const { data: projectAnalysisWorkflows } = useWorkflows(projectId || null, 'ANALYSIS')
  const [projectNotice, setProjectNotice] = useState<string | null>(null)

  // 프로젝트를 바꾸면 옛 프로젝트의 워크플로우 지정은 쓸 수 없어 표준으로 되돌리고 알린다(2026-11-20, lib/workflowScope.ts)
  const handleProjectChange = (next: string) => {
    if (next === projectId) return
    const preprocessName = workflowId ? projectPreprocessWorkflows?.items.find((w) => w.id === workflowId)?.name ?? '지정한' : null
    const analysisName = analysisWorkflowId ? projectAnalysisWorkflows?.items.find((w) => w.id === analysisWorkflowId)?.name ?? '지정한' : null
    setProjectId(next)
    setWorkflowId('')
    setAnalysisWorkflowId('')
    setProjectNotice(projectChangeNotice({ preprocess: preprocessName, analysis: analysisName }))
  }
  const { data: editWorkflowVersions } = useWorkflowVersions(workflowId || null)
  const publishedVersions = useMemo(
    () => (editWorkflowVersions?.items ?? []).filter((v) => v.published_at).sort((a, b) => b.version_number - a.version_number),
    [editWorkflowVersions],
  )
  const previewVersionId = useMemo(() => {
    if (versionMode === 'pinned' && versionNumber != null) {
      return publishedVersions.find((v) => v.version_number === versionNumber)?.id ?? null
    }
    return publishedVersions[0]?.id ?? null
  }, [versionMode, versionNumber, publishedVersions])
  const { data: previewGraph } = useWorkflowGraph(workflowId || null, previewVersionId)
  const { data: analysisWorkflowVersions } = useWorkflowVersions(analysisWorkflowId || null)
  const analysisPublishedVersions = useMemo(
    () => (analysisWorkflowVersions?.items ?? []).filter((v) => v.published_at).sort((a, b) => b.version_number - a.version_number),
    [analysisWorkflowVersions],
  )

  const handleEdit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!name.trim()) {
      setIsNameMissing(true)
      return
    }
    setIsNameMissing(false)
    try {
      await updateCollection.mutateAsync({
        id: collection.id,
        name: name.trim(),
        description: description.trim() || undefined,
        project_id: projectId || undefined,
        default_security_level: securityLevel || null,
        default_document_type: (documentType || null) as DocumentType | null,
        ...(workflowId
          ? { default_workflow_id: workflowId, default_workflow_version: versionMode === 'pinned' ? versionNumber : null }
          : { clear_default_workflow: true }),
        ...(analysisWorkflowId
          ? {
            default_analysis_workflow_id: analysisWorkflowId,
            default_analysis_workflow_version: analysisVersionMode === 'pinned' ? analysisVersionNumber : null,
          }
          : { clear_default_analysis_workflow: true }),
      })
      onClose()
    } catch {
      // 창은 열어 둔다. 오류는 updateCollection.isError로 보여 준다.
    }
  }

  const handleReprocess = async (kind: ReprocessKind) => {
    setReprocessConfirming(null)
    setReprocessResult(null)
    try {
      if (kind === 'full') {
        const result = await reprocessFromStart.mutateAsync(collection.id)
        const reasons = Object.entries(result.skipped_reasons ?? {}).map(([reason, count]) => `${reason} ${count}건`)
        setReprocessResult(
          `${result.queued}건 처음부터 재처리 시작됨${result.skipped ? ` (${result.skipped}건 건너뜀: ${reasons.join(', ')})` : ''}`,
        )
        return
      }
      const result = await reprocessCollection.mutateAsync(collection.id)
      setReprocessResult(`${result.queued}건 청크·임베딩 다시 만들기 시작됨${result.skipped ? ` (${result.skipped}건 건너뜀)` : ''}`)
    } catch {
      // 실패 원인은 아래 알림이 보여 준다
    }
  }

  const handleExport = async () => {
    setIsExporting(true)
    try {
      const { data } = await apiClient.get(`/collections/${collection.id}/export`, { responseType: 'blob' })
      const url = URL.createObjectURL(data)
      const a = document.createElement('a')
      a.href = url
      a.download = `collection-${collection.id}-export.json`
      a.click()
      URL.revokeObjectURL(url)
    } finally {
      setIsExporting(false)
    }
  }

  const docCount = collection.document_count
  const isReprocessPending = reprocessCollection.isPending || reprocessFromStart.isPending
  const confirmMessage = reprocessConfirming === 'full'
    ? `문서 ${docCount}건을 워크플로우 최신 버전으로 추출부터 다시 처리합니다. 문서마다 원본 파싱부터 다시 하므로 시간이 걸리고, 품질 경고가 있으면 검토 대기로 멈출 수 있습니다. 계속할까요?`
    : `문서 ${docCount}건의 청크와 임베딩만 이미 추출된 텍스트로 다시 만듭니다. 예상 소요 시간은 약 ${Math.max(1, Math.ceil(docCount * 0.5))}분입니다. 계속할까요?`

  return (
    <Modal
      isOpen
      size="lg"
      isDismissible={false}
      title="컬렉션 수정"
      onClose={onClose}
      footer={
        <>
          <Button variant="secondary" onClick={onClose}>취소</Button>
          <Button
            type="submit"
            form={FORM_ID}
            variant="primary"
            disabled={updateCollection.isPending || !name.trim()}
            icon={updateCollection.isPending ? <Loader2 size={14} aria-hidden="true" style={{ animation: 'spin 1s linear infinite' }} /> : undefined}
          >
            저장
          </Button>
        </>
      }
    >
      <form id={FORM_ID} onSubmit={handleEdit} style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-4)' }}>
        <Field label="이름 *" error={isNameMissing ? '이름을 입력하세요.' : undefined}>
          {(id) => (
            <Input
              id={id}
              type="text"
              value={name}
              onChange={(e) => {
                setName(e.target.value)
                setIsNameMissing(false)
              }}
              placeholder="컬렉션 이름"
              required
            />
          )}
        </Field>

        <Field label="설명">
          {(id) => (
            <Textarea id={id} value={description} onChange={(e) => setDescription(e.target.value)} placeholder="선택 사항" rows={3} />
          )}
        </Field>

        <Field label="기본 보안등급">
          {(id) => (
            <Select id={id} value={securityLevel} onChange={(e) => setSecurityLevel(e.target.value as '' | SecurityLevel)}>
              <option value="">지정 안 함 (공개)</option>
              {SECURITY_LEVELS.map((level) => (
                <option key={level} value={level}>{SECURITY_LEVEL_LABELS[level]}</option>
              ))}
            </Select>
          )}
        </Field>

        <DocumentTypeField
          value={documentType}
          onChange={setDocumentType}
          hint="유형을 따로 고르지 않은 문서에 적용합니다. 바꾼 뒤에는 문서를 재처리해야 제목 구조와 청크에 반영됩니다."
        />

        {!routeProjectId && (
          <Field
            label="프로젝트"
            hint="프로젝트를 지정하면 해당 프로젝트의 모든 멤버가 이 컬렉션에 자동으로 접근할 수 있습니다. 이미 프로젝트에 속한 컬렉션을 개인 컬렉션으로 되돌리는 것은 이 화면에서 지원하지 않습니다."
          >
            {(id) => (
              <Select id={id} value={projectId} onChange={(e) => handleProjectChange(e.target.value)}>
                <option value="" disabled={!!collection.project_id}>개인 컬렉션 (프로젝트 없음)</option>
                {projects.map((p) => (
                  <option key={p.id} value={p.id}>{p.name}</option>
                ))}
              </Select>
            )}
          </Field>
        )}

        {projectNotice && <Alert tone="warning">{projectNotice}</Alert>}

        <Field
          label="문서 처리 — 기본 워크플로우"
          hint={`이 컬렉션에 업로드되는 문서에 기본 적용될 전처리 워크플로우입니다.${collection.project_id ? '' : ' 개인 컬렉션은 프로젝트에 속한 커스텀 워크플로우를 가질 수 없어 시스템 기본값만 선택할 수 있습니다.'}`}
        >
          {(id) => (
            <Select
              id={id}
              value={workflowId}
              onChange={(e) => {
                setWorkflowId(e.target.value)
                setVersionMode('latest')
                setVersionNumber(null)
              }}
            >
              <option value="">표준 전처리 (시스템 기본값)</option>
              {workflowsForProject(projectPreprocessWorkflows?.items, projectId).map((wf) => (
                <option key={wf.id} value={wf.id}>{wf.name}</option>
              ))}
            </Select>
          )}
        </Field>

        {workflowId && (
          <VersionPicker
            idPrefix="edit"
            mode={versionMode}
            onModeChange={setVersionMode}
            versionNumber={versionNumber}
            onVersionChange={setVersionNumber}
            versions={publishedVersions}
          />
        )}

        {workflowId && previewGraph && previewGraph.blocks.length > 0 && (
          <Alert tone="info">{buildBlockChainPreview(previewGraph)}</Alert>
        )}

        <Field label="기본 분석 워크플로우" hint={ANALYSIS_WORKFLOW_HINT}>
          {(id) => (
            <Select
              id={id}
              value={analysisWorkflowId}
              onChange={(e) => {
                setAnalysisWorkflowId(e.target.value)
                setAnalysisVersionMode('latest')
                setAnalysisVersionNumber(null)
              }}
            >
              <option value="">표준 분석 (시스템 기본값)</option>
              {workflowsForProject(projectAnalysisWorkflows?.items, projectId).map((wf) => (
                <option key={wf.id} value={wf.id}>{wf.name}</option>
              ))}
            </Select>
          )}
        </Field>

        {analysisWorkflowId && (
          <VersionPicker
            idPrefix="edit_analysis"
            mode={analysisVersionMode}
            onModeChange={setAnalysisVersionMode}
            versionNumber={analysisVersionNumber}
            onVersionChange={setAnalysisVersionNumber}
            versions={analysisPublishedVersions}
          />
        )}

        {analysisWorkflowId && (
          <AnalysisOutputsNotice
            workflowId={analysisWorkflowId}
            pinnedVersion={analysisVersionMode === 'pinned' ? analysisVersionNumber : null}
          />
        )}

        <SearchSettingsSection key={collection.id} collection={collection} />

        {updateCollection.isError && <ErrorAlert error={updateCollection.error} message="컬렉션을 수정하지 못했습니다." />}
        {reprocessResult && <Alert tone="success">{reprocessResult}</Alert>}
        {reprocessCollection.isError && <ErrorAlert error={reprocessCollection.error} message="컬렉션 문서를 다시 처리하지 못했습니다." />}
        {reprocessFromStart.isError && <ErrorAlert error={reprocessFromStart.error} message="컬렉션 문서를 처음부터 다시 처리하지 못했습니다." />}

        {reprocessConfirming ? (
          <Alert tone="danger">
            <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-2)' }}>
              <span>{confirmMessage}</span>
              <div style={{ display: 'flex', gap: 'var(--space-2)', justifyContent: 'flex-end' }}>
                <Button size="sm" variant="secondary" onClick={() => setReprocessConfirming(null)}>취소</Button>
                <Button size="sm" variant="danger" disabled={isReprocessPending} onClick={() => handleReprocess(reprocessConfirming)}>확인</Button>
              </div>
            </div>
          </Alert>
        ) : (
          <Field
            label="다시 처리"
            hint="처음부터 다시 처리는 원본 파싱부터 다시 해 추출·표·쪽 번호 개선까지 반영합니다. 청크·임베딩만 다시 만들기는 이미 추출된 텍스트로 빠르게 다시 자릅니다."
          >
            {() => (
              <div style={{ display: 'flex', gap: 'var(--space-2)', flexWrap: 'wrap' }}>
                <Button
                  variant="secondary"
                  disabled={isReprocessPending || docCount === 0}
                  onClick={() => setReprocessConfirming('full')}
                  icon={reprocessFromStart.isPending ? <Loader2 size={14} aria-hidden="true" style={{ animation: 'spin 1s linear infinite' }} /> : undefined}
                >
                  처음부터 다시 처리 (추출부터)
                </Button>
                <Button
                  variant="secondary"
                  disabled={isReprocessPending || docCount === 0}
                  onClick={() => setReprocessConfirming('chunks')}
                  icon={reprocessCollection.isPending ? <Loader2 size={14} aria-hidden="true" style={{ animation: 'spin 1s linear infinite' }} /> : undefined}
                >
                  청크·임베딩만 다시 만들기
                </Button>
              </div>
            )}
          </Field>
        )}

        <Button variant="secondary" isBlock disabled={isExporting} onClick={handleExport}
          icon={isExporting ? <Loader2 size={14} aria-hidden="true" style={{ animation: 'spin 1s linear infinite' }} /> : undefined}
        >
          RAG 데이터 내보내기 (JSON)
        </Button>
      </form>
    </Modal>
  )
}
