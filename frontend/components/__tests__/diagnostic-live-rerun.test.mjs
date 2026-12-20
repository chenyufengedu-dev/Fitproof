import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { singleResultSource } from './_singleSource.mjs'

const liveModule = await import('../verify/liveVerification.mjs').catch(() => null)
const pageSource = readFileSync(new URL('../../app/page.tsx', import.meta.url), 'utf8')
const resultSource = singleResultSource
const apiSource = readFileSync(new URL('../../lib/api.ts', import.meta.url), 'utf8')

test('working and completed events update one real trace row', () => {
  assert.ok(liveModule, 'liveVerification.mjs should provide trace event merging')
  const working = { step: 'reasoning_model', label: '调用推理模型', status: 'working' }
  const completed = { step: 'reasoning_model', label: '调用推理模型', status: 'done', detail: '3771.9 ms' }
  const first = liveModule.mergeTraceStep([], working)
  const second = liveModule.mergeTraceStep(first, completed)
  assert.equal(second.length, 1)
  assert.deepEqual(second[0], completed)
})

test('sample data answers from preset results without any network call', () => {
  const verify = pageSource.slice(
    pageSource.indexOf('async function handleVerifySingleClaim'),
    pageSource.indexOf('function renderVerifyContent'),
  )
  const sampleReturn = verify.indexOf('if (sampleResult) return sampleResult')
  assert.ok(sampleReturn > 0, 'sample results must short-circuit')
  assert.ok(sampleReturn < verify.indexOf('verifyClaimStream'), 'sample check must come before the stream request')
  assert.ok(sampleReturn < verify.indexOf('appendHistory'), 'sample results must not be written into history')
  assert.doesNotMatch(pageSource, /handleReverifySingleClaim|onReverifyClaim/)
})

test('non-stream fallback only runs when the stream never started', () => {
  assert.match(apiSource, /class StreamUnavailableError/)
  assert.match(pageSource, /e instanceof StreamUnavailableError\) return verifyClaim\(/)
})

test('verification is on demand: nothing runs on mount, one request per claim', () => {
  const mountEffect = resultSource.slice(resultSource.indexOf('mountedRef.current = true'), resultSource.indexOf('function retryClaim'))
  assert.doesNotMatch(mountEffect, /runClaim/)
  assert.match(resultSource, /const existing = runPromisesRef\.current\.get\(index\)/)
  assert.doesNotMatch(resultSource, /runFreshClaim|freshVerifyStates|revealedClaims/)
  assert.match(resultSource, /if \(shouldRun\) void runClaim\(claimIndex\)/)
  assert.match(resultSource, /mergeTraceStep/)
})

test('a newly verified claim marks advice stale and invalidates the poster', () => {
  assert.match(resultSource, /derivedRefreshNeededRef\.current = true/)
  assert.match(resultSource, /function invalidateSharePoster/)
  assert.match(resultSource, /setShareBlob\(null\)/)
})

test('action advice remains visible while a shared refresh promise runs', () => {
  assert.match(resultSource, /actionsRefreshPromiseRef/)
  assert.match(resultSource, /singleActionsRef/)
  assert.match(resultSource, /function queueActionRefresh/)
  assert.doesNotMatch(resultSource, /setSingleActions\(\[\]\)/)
})

test('share stays clickable and waits for live verification and latest actions', () => {
  assert.match(resultSource, /runPromisesRef/)
  assert.match(resultSource, /await Promise\.allSettled/)
  assert.match(resultSource, /await actionsRefreshPromiseRef\.current/)
  assert.match(resultSource, /buildShareRequest\(source, statesRef\.current, singleActionsRef\.current\)/)
  assert.doesNotMatch(resultSource, /disabled=\{!shareReady \|\| shareBusy\}/)
})

test('SSE parser preserves stage identity and working status', () => {
  assert.match(apiSource, /step: event\.step/)
  assert.match(apiSource, /status: event\.step\?\.endsWith\('_start'\) \? 'working' : 'done'/)
})
