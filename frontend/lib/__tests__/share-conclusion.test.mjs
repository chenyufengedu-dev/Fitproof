import assert from 'node:assert/strict'
import test from 'node:test'

import { shortenConclusion } from '../share/buildFallbackShareSummary.ts'

const LONG = '该说法需补充严格前提：只有部分低危人群可先进行4-12周生活方式干预，若干预后血压仍不达标，应尽早启动降压药物治疗；对于已在服用降压药的人，生活方式治疗有效时可在医生评估下酌情调整临床用药，但绝不能自行随意停药或减药，必须逐步调整。因此准确表述应为：部分低危患者可能使血压恢复正常；已用药者是否减停药物，须由医生决定，不可自行停药。'

test('分享图放不下整段结论时，保留最后的用药提醒', () => {
  for (const limit of [100, 150]) {
    const short = shortenConclusion(LONG, limit)
    assert.ok(short.length <= limit, `${short.length} > ${limit}`)
    assert.match(short, /^该说法需补充严格前提/)
    assert.match(short, /…/)
    assert.match(short, /不可自行停药。$/)
  }
})

test('短结论原样显示，第一句就太长时照旧截断', () => {
  assert.equal(shortenConclusion('一般不必丢蛋黄。', 100), '一般不必丢蛋黄。')
  const short = shortenConclusion('长'.repeat(300), 100)
  assert.ok(short.length <= 100 && short.endsWith('…'))
})
