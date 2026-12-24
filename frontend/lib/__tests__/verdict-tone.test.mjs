import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import verdictToneModule from '../../server/share-poster/verdict-tone.js'
import stampModule from '../../server/share-poster/stamp.js'

const { verdictTone } = verdictToneModule

test('只有可以照着信的结论才是绿色', () => {
  const cases = [
    ['可信', '低', 'good'],
    ['基本可信', '低', 'good'],
    ['较公认', '低', 'good'],
    ['证据不足', '低', 'caution'],
    ['证据不足，不建议采纳', '低', 'caution'],
    ['需要加条件', '低', 'caution'],
    ['基本可信', '中', 'caution'],
    ['不建议采纳', '低', 'bad'],
    ['不可信', '低', 'bad'],
    ['需要加条件', '高', 'bad'],
    ['', '', 'unknown'],
  ]
  for (const [verdict, risk, tone] of cases) assert.equal(verdictTone(verdict, risk), tone, `${verdict}·${risk}`)
})

test('分享图的印章也用同一条规则', () => {
  assert.equal(stampModule.stampLabel('需要加条件'), '需加条件')
  assert.equal(stampModule.stampLabel('需加条件'), '需加条件')
  assert.equal(stampModule.stampColor('基本可信', '低'), '#0B8F82')
  assert.equal(stampModule.stampColor('基本可信', '中'), '#D58A00')
  assert.equal(stampModule.stampColor('需要加条件', '高'), '#D64545')
})

test('样例的每条说法单独核验后都有行动建议，且只引用自己的证据', () => {
  const sample = JSON.parse(readFileSync(new URL('../../data/single-sample.json', import.meta.url), 'utf8'))
  sample.claims.forEach((_, index) => {
    const own = sample.sample_actions.filter((action) => action.claim_indices.every((item) => item === index))
    assert.ok(own.length > 0, `第 ${index + 1} 条没有建议`)
    for (const action of own) {
      for (const id of action.evidence_ids) assert.ok(sample.sample_verify_results[index].cited_evidence_ids.includes(id), id)
    }
  })
})
