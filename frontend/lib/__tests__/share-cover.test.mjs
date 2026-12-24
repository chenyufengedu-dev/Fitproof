import assert from 'node:assert/strict'
import { existsSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

import renderer from '../../server/share-poster/render_mobile_v9_4_compact.js'
import finalRenderer from '../../server/share-poster/render_mobile_v9_6_9x16.js'

const { safeCover, renderMobileV94CompactTemplate } = renderer

test('分享图封面不会让服务器去访问任意地址', () => {
  for (const bad of [
    'http://169.254.169.254/latest/meta-data', 'http://127.0.0.1:8000/api/health', 'file:///etc/passwd',
    'https://douyinpic.com.evil.com/a.jpg', '/sample-assets/../../package.json', 'javascript:alert(1)', '', null,
  ]) assert.match(safeCover(bad), /^data:image\/svg\+xml,/, String(bad))
})

test('抖音封面、视频截图和样例图照常显示', () => {
  const douyin = 'https://p3-pc-sign.douyinpic.com/a.jpeg?x=1'
  assert.equal(safeCover(douyin), douyin)
  assert.match(safeCover('data:image/jpeg;base64,/9j/'), /^data:image\/jpeg/)
  assert.ok(existsSync(fileURLToPath(safeCover('/sample-assets/egg-cover.svg'))))
})

test('不知道时长时不画角标', () => {
  const data = (duration) => ({
    video: { title: 't', duration }, coreConclusion: { text: 'c' }, actions: [], references: [],
    claims: [{ time: '0:10', quote: 'q', conclusion: 'c', status: '可信', riskLevel: '低' }],
  })
  assert.doesNotMatch(renderMobileV94CompactTemplate(data('—')), /<span>—<\/span><\/div>/)
  assert.match(renderMobileV94CompactTemplate(data('1:20')), /<span>1:20<\/span>/)
})

test('分享图标明内容由 AI 生成', () => {
  const html = finalRenderer.renderMobileV969x16Template({
    video: { title: 't', author: 'a' }, coreConclusion: { text: 'c' }, claims: [{ time: '0:10', quote: 'q', conclusion: 'c', status: '可信', riskLevel: '低' }], actions: [], references: [],
  })
  assert.match(html, /<footer>[\s\S]*内容由 AI 生成/)
})
