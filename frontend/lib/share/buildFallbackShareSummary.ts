import type { ShareSummary, ShareSummaryRequest } from './types'

// 放不下时优先在句号处收尾，并用省略号标明没写完。
// 不能换成「请查看完整报告」：图上的二维码只到网站首页，扫码看不到这份报告。
const safeText = (value: string, limit: number) => {
  const text = (value || '').replace(/\s+/g, ' ').trim()
  if (text.length <= limit) return text
  const head = text.slice(0, limit - 1)
  const sentenceEnd = Math.max(...['。', '；', '！', '？'].map((mark) => head.lastIndexOf(mark)))
  return `${sentenceEnd >= limit / 2 ? head.slice(0, sentenceEnd + 1) : head}…`
}

const WARNING = /不能|不可|不要|不得|切勿|禁止|禁忌|就医|医生/

// 结论放不下时，不能只留开头：「不可自行停药」这类提醒常写在最后，截掉会误导人。
// 先留第一句，再留放得下的提醒，还有空位才放其他句子；省掉的地方用省略号标明。
export const shortenConclusion = (value: string, limit: number) => {
  const text = (value || '').replace(/\s+/g, ' ').trim()
  if (text.length <= limit) return text
  const sentences = text.match(/[^。；！？]+[。；！？]?/g) || []
  const kept = new Set<number>()
  let left = limit - 2 // 给省略号留位置
  const rest = sentences.map((_, index) => index).slice(1)
  for (const index of [0, ...rest.filter((i) => WARNING.test(sentences[i])).reverse(), ...rest]) {
    if (kept.has(index) || sentences[index].length > left) {
      if (index === 0) return safeText(text, limit)
      continue
    }
    kept.add(index)
    left -= sentences[index].length
  }
  return sentences.map((sentence, index) => (kept.has(index) ? sentence : '…')).join('').replace(/…+/g, '…')
}

const priority = (claim: ShareSummaryRequest['claims'][number]) => {
  let score = claim.index * -1
  if (claim.risk_level.includes('高')) score += 400
  else if (claim.risk_level.includes('中')) score += 100
  if (/不建议|不可信|误导/.test(claim.verdict)) score += 300
  else if (/条件|不足/.test(claim.verdict)) score += 200
  return score
}

export function buildFallbackShareSummary(payload: ShareSummaryRequest): ShareSummary {
  const selected = [...payload.claims].sort((left, right) => priority(right) - priority(left)).slice(0, 2)
  const allowedEvidence = new Set(selected.flatMap((claim) => claim.evidence_ids))
  const seenDocuments = new Set<string>()
  const references = payload.evidence_catalog.flatMap((evidence) => {
    if (!allowedEvidence.has(evidence.evidence_id)) return []
    const key = `${evidence.organization}\u0000${evidence.document_title}\u0000${evidence.year}`
    if (seenDocuments.has(key)) return []
    seenDocuments.add(key)
    return [{
      organization: safeText(evidence.organization, 30),
      document_title: safeText(evidence.document_title, 44),
      year: evidence.year,
    }]
  }).slice(0, 2)

  const firstAction = payload.actions[0]
  const actionSource = firstAction
    ? [
        `适用情境：${firstAction.condition}；${firstAction.steps.map((step) => (
          step.note ? `${step.title}（${step.note}）` : step.title
        )).join('，')}`,
        firstAction.caution ? `注意：${firstAction.caution}` : '',
      ].filter(Boolean).join('；')
    : ''

  return {
    headline: safeText(`${payload.topic || '健康说法核验'}，重点结论`, 24),
    claim_count: payload.claims.length,
    video: {
      author: safeText(payload.video.author, 24),
      title: safeText(payload.video.title, 48),
      cover_image: payload.video.cover_image,
    },
    featured_claims: selected.map((claim) => ({
      source_index: claim.index,
      time: claim.time,
      original_claim: claim.source_quote,
      verdict: claim.verdict,
      risk_level: claim.risk_level,
      evidence_strength: claim.evidence_strength,
      correction: shortenConclusion(claim.correction, 150),
    })),
    action_tip: safeText(actionSource, 100),
    action_condition: firstAction ? safeText(firstAction.condition, 50) : '',
    action_caution: firstAction ? safeText(firstAction.caution || '', 80) : '',
    actions: firstAction ? firstAction.steps.slice(0, 3).map((step) => ({
      icon: step.icon || 'general',
      title: safeText(step.title, 24),
      desc: safeText(step.note || '', 42),
    })) : [],
    references,
    used_fallback: true,
  }
}
