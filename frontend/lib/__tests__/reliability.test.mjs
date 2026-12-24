import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { followupSingleStream, verifyClaimStream } from '../api.ts'
import { bucketOf, dayKey } from '../profile.ts'
import { evidenceTraceLabel } from '../single.ts'
import { buildFallbackShareSummary } from '../share/buildFallbackShareSummary.ts'

function mockStream(t, events) {
  const body = events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join('')
  t.mock.method(globalThis, 'fetch', async () => new Response(body, { status: 200 }))
}

test('「证据不足」即使风险低，也不算站得住脚', () => {
  const bucket = (verdict, risk_level) => bucketOf({ result: { verdict, risk_level } })
  assert.equal(bucket('证据不足', '低'), '需留意')
  assert.equal(bucket('需要加条件', '低'), '需留意')
  assert.equal(bucket('可信', '低'), '站得住脚')
})

test('足迹按本地日期归类，不按 UTC', () => {
  const early = new Date(2026, 0, 5, 0, 30)
  const late = new Date(2026, 0, 5, 23, 30)
  assert.equal(dayKey(early.toISOString()), '2026-01-05')
  assert.equal(dayKey(late.toISOString()), '2026-01-05')
})

test('答疑没收到结束标记就断开，不能当成完整回答', async (t) => {
  mockStream(t, [{ type: 'delta', content: '说到一半' }])
  await assert.rejects(followupSingleStream({ question: 'q', history: [] }, () => {}), /中断/)
})

test('答疑正常结束时返回完整回答', async (t) => {
  mockStream(t, [{ type: 'delta', content: '说完了' }, { type: 'done' }])
  assert.deepEqual(await followupSingleStream({ question: 'q', history: [] }, () => {}), { answer: '说完了' })
})

test('结论已到、后续溯源出错时，保留结论', async (t) => {
  const result = { verdict: '可信', cited_evidence_ids: [], evidence: [] }
  mockStream(t, [{ type: 'result', result }, { type: 'error', message: '溯源失败' }])
  assert.equal((await verifyClaimStream({ claim: 'c' }, () => {}, () => {})).verdict, '可信')
})

test('只有科普资料支撑时，不写可信度高', () => {
  const evidence = [{ id: 'E-1', source_doc: '某科普', source_level: 'popular', strength: '科普资料' }]
  const label = evidenceTraceLabel({ evidence, cited_evidence_ids: ['E-1'], evidence_status: 'matched', strength: '低' })
  assert.match(label, /仅供参考/)
  assert.doesNotMatch(label, /可信度高/)
})

test('分享图放不下的结论在句末截断，不引导去看不存在的完整报告', () => {
  const claim = { index: 0, claim: 'c', source_quote: 'c', time: '0:12', verdict: '可信', risk_level: '低', evidence_strength: '低', evidence_ids: [], correction: '这句话有二十个字左右用来测试截断位置。'.repeat(12) }
  const summary = buildFallbackShareSummary({ topic: 't', video: { author: 'a', title: 't' }, claims: [claim], actions: [], evidence_catalog: [] })
  const { correction } = summary.featured_claims[0]
  assert.ok(correction.length <= 150)
  assert.match(correction, /。…$/)
  assert.doesNotMatch(JSON.stringify(summary), /完整报告/)
})

test('答疑里的空行要保留，否则列表会粘进上一段', () => {
  const source = readFileSync(new URL('../../components/ChatMarkdown.tsx', import.meta.url), 'utf8')
  const pattern = source.match(/\.replace\((\/[^/]+\/g), ' '\)\.trim\(\)/)[1]
  const collapse = new RegExp(pattern.slice(1, -2), 'g')
  assert.equal('不可以。\n\n- 第一条  [1]'.replace(collapse, ' '), '不可以。\n\n- 第一条 [1]')
})

test('行动建议的依据按文献名显示，不露出内部编号', () => {
  const source = readFileSync(new URL('../../components/single/ActionAdviceCard.tsx', import.meta.url), 'utf8')
  assert.match(source, /《\{doc\}》/)
  assert.doesNotMatch(source, /\[\{item\.id\}\]/)
})
