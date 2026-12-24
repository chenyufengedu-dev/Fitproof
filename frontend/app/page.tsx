'use client'

import { useRef, useState, type ReactNode } from 'react'
import type { Claim, PageState, SingleActionAdvice, SingleAnalyzeRejectedResponse, SingleAnalyzeResponse, SingleSampleData, VerifyResult } from '@/types'
import InputPage from '@/components/InputPage'
import ContentRejectionModal from '@/components/ContentRejectionModal'
import LoadingPage from '@/components/LoadingPage'
import SingleResultPage from '@/components/SingleResultPage'
import { analyzeSingle, analyzeSingleUpload, StreamUnavailableError, verifyClaim, verifyClaimStream } from '@/lib/api'
import type { ReasoningStep } from '@/components/verify/ReasoningTrace'
import BottomNav from '@/components/BottomNav'
import KnowledgeTab from '@/components/KnowledgeTab'
import ProfileTab from '@/components/ProfileTab'
import { appendHistory } from '@/lib/history'

// 后端地址：本地开发在 .env.local 设 NEXT_PUBLIC_API_URL=http://localhost:8000；
// 部署时设为网站自己的地址（nginx 把 /api/* 转给 Python 后端）。不设时只有「用样例数据」可用。
const API_BASE_URL = process.env.NEXT_PUBLIC_API_URL || ''
type TabId = 'verify' | 'knowledge' | 'profile'

export default function Home() {
  const [pageState, setPageState] = useState<PageState>('input')
  const [topic, setTopic] = useState('')
  const [inputError, setInputError] = useState<string>('')
  const [rejection, setRejection] = useState<SingleAnalyzeRejectedResponse | null>(null)
  const [singleData, setSingleData] = useState<SingleAnalyzeResponse | null>(null)
  const [sampleVerifyResults, setSampleVerifyResults] = useState<VerifyResult[] | null>(null)
  const [sampleActions, setSampleActions] = useState<SingleActionAdvice[] | null>(null)
  const [activeTab, setActiveTab] = useState<TabId>('verify')
  // 加载进度起点：由永不卸载的 Home 持有，切 Tab 再回来进度条能续算而非归零
  const [loadingStartedAt, setLoadingStartedAt] = useState<number>(0)
  const [lastLink, setLastLink] = useState('')
  // 每次分析一个编号；取消或重新开始后，旧请求的结果晚到也不会顶掉当前页面
  const analysisRunRef = useRef(0)
  // 取消时真正断开请求，后端才知道停下，不再继续花钱
  const analysisAbortRef = useRef<AbortController | null>(null)

  function cancelAnalysis() {
    analysisRunRef.current += 1
    analysisAbortRef.current?.abort()
    setPageState('input')
  }

  async function handleAnalyzeSingle(link: string, topicName: string) {
    const run = ++analysisRunRef.current
    analysisAbortRef.current?.abort()
    const { signal } = (analysisAbortRef.current = new AbortController())
    setLastLink(link)
    setInputError('')
    setRejection(null)
    setTopic(topicName)
    setSingleData(null)
    setSampleVerifyResults(null)
    setSampleActions(null)
    setLoadingStartedAt(Date.now())
    setPageState('loading')
    try {
      const data = await analyzeSingle(link, topicName, signal)
      if (run !== analysisRunRef.current) return
      if (data.status === 'rejected') {
        setRejection(data)
        setPageState('input')
        return
      }
      setSingleData(data)
      setTopic(data.topic || topicName)
      setPageState('singleClaims')
    } catch (e) {
      if (run !== analysisRunRef.current) return
      const msg = e instanceof Error ? e.message : '单视频分析失败，请稍后重试'
      setInputError(msg.includes('不是具体的抖音视频链接')
        ? msg
        : `${msg}。若链接反复失败，可用「从手机相册选择视频」上传本地文件分析。`)
      setPageState('input')
    }
  }

  async function handleAnalyzeUpload(file: File, topicName: string) {
    const run = ++analysisRunRef.current
    analysisAbortRef.current?.abort()
    const { signal } = (analysisAbortRef.current = new AbortController())
    setInputError('')
    setRejection(null)
    setTopic(topicName)
    setSingleData(null)
    setSampleVerifyResults(null)
    setSampleActions(null)
    setLoadingStartedAt(Date.now())
    setPageState('loading')
    try {
      const data = await analyzeSingleUpload(file, topicName, signal)
      if (run !== analysisRunRef.current) return
      if (data.status === 'rejected') {
        setRejection(data)
        setPageState('input')
        return
      }
      setSingleData(data)
      setTopic(data.topic || topicName)
      setPageState('singleClaims')
    } catch (e) {
      if (run !== analysisRunRef.current) return
      const msg = e instanceof Error ? e.message : '本地视频分析失败，请稍后重试'
      setInputError(msg)
      setPageState('input')
    }
  }

  function handleSingleSampleLoaded(sample: SingleSampleData) {
    setInputError('')
    setRejection(null)
    setTopic(sample.topic)
    setSingleData({
      status: 'accepted',
      scope: sample.scope || 'explicit_claim',
      reference: sample.reference,
      claims: sample.claims,
      keyframes: sample.keyframes,
      topic: sample.topic,
    })
    setSampleVerifyResults(
      sample.sample_verify_results ||
        (sample.sample_verify_result ? [sample.sample_verify_result] : []),
    )
    setSampleActions(sample.sample_actions)
    setPageState('singleClaims')
  }

  async function handleVerifySingleClaim(claim: Claim, index: number, onStep?: (step: ReasoningStep) => void, onResult?: (result: VerifyResult) => void): Promise<VerifyResult> {
    // 样例数据：直接用预置结果，不发请求——只部署前端时样例也能完整演示。
    const sampleResult = sampleVerifyResults?.[index]
    if (sampleResult) return sampleResult
    const result = await verifyClaimStream(claim.claim, topic, claim.video_refs, 5, onStep, onResult)
      .catch((e) => {
        if (e instanceof StreamUnavailableError) return verifyClaim(claim.claim, topic, claim.video_refs, 5)
        throw e
      })
    if (singleData) {
      appendHistory({
        id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        claim: claim.claim,
        signal: claim.signal,
        topic,
        reference: {
          author: singleData.reference.author,
          title: singleData.reference.title,
          url: singleData.reference.url,
        },
        result,
        createdAt: new Date().toISOString(),
      })
    }
    return result
  }

  function renderVerifyContent(): ReactNode {
    if (pageState === 'loading') return <LoadingPage topic={topic} mode="single" startedAt={loadingStartedAt} onCancel={cancelAnalysis} />
    if (pageState === 'singleClaims' && singleData) {
      return <SingleResultPage data={singleData} topic={topic} onBack={() => setPageState('input')} onVerifyClaim={handleVerifySingleClaim} sampleActions={sampleActions} />
    }
    return <InputPage apiBaseUrl={API_BASE_URL} onAnalyzeSingle={handleAnalyzeSingle} onAnalyzeUpload={handleAnalyzeUpload} onSingleSampleLoaded={handleSingleSampleLoaded} initialError={inputError} initialLink={lastLink} />
  }

  return (
    <div className="min-h-screen min-h-[100dvh] bg-white">
      <div className="pb-[var(--bottom-app-inset)]">
        {/* 结果页切走时只隐藏不卸载：卸载会丢掉已核验的结论和答疑记录，回来还得重新点一遍 */}
        {(activeTab === 'verify' || pageState === 'singleClaims') && (
          <div hidden={activeTab !== 'verify'}>{renderVerifyContent()}</div>
        )}
        {activeTab === 'knowledge' && <KnowledgeTab />}
        {activeTab === 'profile' && <ProfileTab />}
      </div>
      <BottomNav activeTab={activeTab} onChange={setActiveTab} />
      {rejection && <ContentRejectionModal result={rejection} onClose={() => setRejection(null)} />}
    </div>
  )
}
