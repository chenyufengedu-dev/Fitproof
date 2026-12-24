// 视频出处：某条观点出自哪条视频的几分几秒（点击弹提示框，不进参考文献）
export interface VideoRef {
  id: number
  time: string
}

export interface Reference {
  id: number
  author: string
  author_avatar_url?: string
  title: string
  claim: string
  url: string
  duration_seconds?: number
  published_at?: string
}

export interface Claim {
  claim: string
  video_refs: VideoRef[]
  signal: '疑似夸大' | '有条件' | '较公认' | '有争议' | string
  /** 语义配图标签，对应 public/claim-icons/{icon}.webp。老数据可能没有，前端回落 general。 */
  icon?: string
  why: string
}

export interface EvidenceEntry {
  id: string
  claim: string
  section?: string
  strength?: string
  topics?: string[]
  source_doc: string
  org?: string
  year?: string
  url: string
  page?: string
  score?: number
  evidence_tier?: '结论' | '全文' | '无' | string
  /** authority=指南/官方机构，research=期刊研究，popular=科普资料。旧记录可能没有。 */
  source_level?: 'authority' | 'research' | 'popular' | string
}

export interface TraceStep {
  step?: string
  label: string
  detail?: string
  hit_count?: number
  ms?: number
  tone?: 'ok' | 'miss' | 'warn'
}

export type ClaimOriginType = 'traditional' | 'outdated_science' | 'concept_confusion' | 'overgeneralized' | 'commercial'

export interface ClaimOrigin {
  type: ClaimOriginType
  explanation: string
}

export interface VerifyResult {
  verdict: string
  risk_level: string
  confidence: string
  strength: string
  correction: string
  cited_evidence_ids: string[]
  evidence: EvidenceEntry[]
  evidence_status: 'matched' | 'not_found' | string
  evidence_tier?: '结论' | '全文' | '无' | string
  claim?: string
  topic?: string
  video_refs?: VideoRef[]
  trace?: TraceStep[]
  claim_origin?: ClaimOrigin | null
}

export interface SingleActionStep {
  title: string
  note?: string
  icon?: string
}

export interface SingleActionAdvice {
  level: 'normal' | 'caution' | 'urgent' | string
  condition: string
  steps: SingleActionStep[]
  caution?: string
  claim_indices: number[]
  evidence_ids: string[]
}

export interface Keyframe {
  time: number
  screen_text: string
  image?: string
}

export type ContentScope = 'explicit_claim' | 'implicit_guidance' | 'health_context_only' | 'unrelated'

export interface SingleAnalyzeResponse {
  status: 'accepted'
  scope: 'explicit_claim' | 'implicit_guidance'
  reference: Omit<Reference, 'claim'> & { claim?: string }
  claims: Claim[]
  keyframes: Keyframe[]
  topic: string
}

export interface SingleAnalyzeRejectedResponse {
  status: 'rejected'
  scope: 'health_context_only' | 'unrelated'
  reason: string
  matched_text: string[]
  reference: Omit<Reference, 'claim'> & { claim?: string }
}

export type SingleAnalyzeResult = SingleAnalyzeResponse | SingleAnalyzeRejectedResponse

export interface SingleSampleData extends Omit<SingleAnalyzeResponse, 'status' | 'scope'> {
  scope?: 'explicit_claim' | 'implicit_guidance'
  sample_verify_results: VerifyResult[]
  sample_actions: SingleActionAdvice[]
  sample_verified_claim_index?: number
  sample_verify_result?: VerifyResult
}

export type PageState = 'input' | 'loading' | 'singleClaims'
