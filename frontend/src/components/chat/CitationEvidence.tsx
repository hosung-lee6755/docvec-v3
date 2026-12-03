import { useState } from 'react'
import { AlertTriangle, ChevronDown, ChevronUp } from 'lucide-react'
import { Badge, Button } from '../ui'
import '../../styles/screens/user.css'

// v3 마일스톤 6 — 검색 결과가 근거가 된 이유. 채팅 인용, 검색 결과, 답변 추적이 함께 쓴다.
// 점수는 검색 단계에서 이미 계산한 값이다. 계산하지 않은 단계(예: 재순위를 끈 컬렉션)는 빠진다.

export interface RetrievalEvidence {
  scores?: { vector?: number; bm25?: number; fused?: number; rerank?: number }
  matched_terms?: string[]
  ocr_confidence?: number
  low_ocr?: boolean
}

const SCORE_LABELS: [keyof NonNullable<RetrievalEvidence['scores']>, string, string][] = [
  ['vector', '의미 유사도', '질문과 뜻이 얼마나 가까운지(벡터 유사도)'],
  ['bm25', '키워드', '질문의 낱말이 얼마나 들어 있는지(BM25, 후보 중 최고를 1로 맞춤)'],
  ['fused', '융합', '의미 유사도와 키워드를 컬렉션 설정의 비중으로 섞은 값'],
  ['rerank', '재순위', '질문과 본문을 함께 읽고 매긴 관련도(0~1)'],
]

function percent(value: number): string {
  return `${Math.round(value * 100)}%`
}

export function LowOcrBadge({ evidence }: { evidence?: RetrievalEvidence | null }) {
  if (!evidence?.low_ocr) return null
  const confidence = evidence.ocr_confidence ?? 0
  return (
    <Badge
      tone="warning"
      title={`이 쪽은 스캔 이미지를 글자로 읽은(OCR) 신뢰도가 ${percent(confidence)}로 낮습니다. 원문과 다를 수 있으니 문서를 열어 확인하세요.`}
    >
      <AlertTriangle size={11} aria-hidden="true" />
      OCR 신뢰도 낮음 {percent(confidence)}
    </Badge>
  )
}

export function CitationEvidence({ evidence }: { evidence?: RetrievalEvidence | null }) {
  const [isOpen, setIsOpen] = useState(false)
  if (!evidence) return null
  const scores = SCORE_LABELS.filter(([key]) => evidence.scores?.[key] !== undefined)
  const terms = evidence.matched_terms ?? []
  if (scores.length === 0 && terms.length === 0 && evidence.ocr_confidence === undefined) return null
  return (
    <div className="user-evidence">
      <Button
        variant="ghost"
        size="sm"
        aria-expanded={isOpen}
        onClick={() => setIsOpen((v) => !v)}
        icon={isOpen ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
      >
        왜 근거가 됐나
      </Button>
      {isOpen && (
        <dl className="user-evidence__dl">
          {scores.map(([key, label, help]) => (
            <ScoreRow key={key} label={label} help={help} value={evidence.scores?.[key] ?? 0} />
          ))}
          <dt className="user-evidence__dt">겹친 낱말</dt>
          <dd className="user-evidence__dd user-evidence__dd--plain">{terms.length ? terms.join(', ') : '없음(뜻으로만 찾음)'}</dd>
          {evidence.ocr_confidence !== undefined && (
            <>
              <dt className="user-evidence__dt">OCR 신뢰도</dt>
              <dd className="user-evidence__dd user-evidence__dd--plain">{percent(evidence.ocr_confidence)}{evidence.low_ocr ? ' (기준 미달)' : ''}</dd>
            </>
          )}
        </dl>
      )}
    </div>
  )
}

function ScoreRow({ label, help, value }: { label: string; help: string; value: number }) {
  // 점수는 대부분 0~1이다. 막대는 그 범위로 자르고, 숫자는 그대로 보여 준다.
  const width = Math.max(0, Math.min(1, value)) * 100
  return (
    <>
      <dt className="user-evidence__dt" title={help}>{label}</dt>
      <dd className="user-evidence__dd">
        <span aria-hidden="true" className="user-evidence__bar">
          <span className="user-evidence__fill" style={{ width: `${width}%` }} />
        </span>
        {value.toFixed(3)}
      </dd>
    </>
  )
}

// 인용 구절 확인(V1, 2026-12-02). 답변에서 [n]이 붙은 문장의 구절이 n번 발췌문에 실제로 있는지 서버가 글자로 견준 결과다.
// 인용마다 확인됨·확인 안 됨만 보여 주고, 답변 전체에 등급이나 색 단계를 매기지 않는다.
export interface QuoteCheck {
  status: 'chunk' | 'context' | 'unverified'
  quote?: string | null
  start?: number | null
  end?: number | null
}

const QUOTE_LABELS: Record<QuoteCheck['status'], { text: string; title: string; tone: 'success' | 'neutral' | 'warning' }> = {
  chunk: { text: '구절 확인됨', title: '답변 문장의 구절이 이 발췌문에 그대로 있습니다. 아래 본문에 표시했습니다.', tone: 'success' },
  context: { text: '주변 문맥에서 확인', title: '답변 문장의 구절이 이 발췌문 앞뒤 문맥(같은 절)에 있습니다.', tone: 'neutral' },
  unverified: { text: '구절 확인 안 됨', title: '답변 문장과 같은 구절을 이 발췌문에서 찾지 못했습니다. 뜻을 바꿔 쓴 것일 수 있으니 원문을 확인하세요.', tone: 'warning' },
}

export function QuoteCheckBadge({ check }: { check?: QuoteCheck | null }) {
  if (!check) return null
  const label = QUOTE_LABELS[check.status]
  if (!label) return null
  return <Badge tone={label.tone} title={label.title}>{label.text}</Badge>
}

// 확인된 구절을 발췌문 안에서 강조한다. 범위가 본문과 맞지 않으면(예전 답변 등) 그대로 보여 준다
export function QuotedText({ text, check }: { text: string; check?: QuoteCheck | null }) {
  const start = check?.status === 'chunk' ? check.start : null
  const end = check?.status === 'chunk' ? check.end : null
  if (start == null || end == null || start < 0 || end > text.length || start >= end || text.slice(start, end) !== check?.quote) {
    return <>{text}</>
  }
  return (
    <>
      {text.slice(0, start)}
      <mark className="user-chat__quote">{text.slice(start, end)}</mark>
      {text.slice(end)}
    </>
  )
}
