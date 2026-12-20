import path from 'node:path'
import { pathToFileURL } from 'node:url'
import type { PosterData } from '@/lib/share/types'
import { RENDERER_PARTS, resolvePosterFrontendRoot } from './posterRoot.mjs'

export const runtime = 'nodejs'
export const dynamic = 'force-dynamic'

type PosterRenderer = {
  generateMobileV969x16Poster: (data: PosterData) => Promise<Buffer>
}

// 同时最多渲染几张图。超过就直接告诉用户稍后再试，而不是在服务器上排长队把内存吃满。
const MAX_CONCURRENT_RENDERS = Number(process.env.POSTER_MAX_CONCURRENT || 2)
// 正常的海报数据只有几 KB；限制体积，防止有人塞超大 JSON 让渲染卡死
const MAX_BODY_BYTES = 256 * 1024
let activeRenders = 0

export async function POST(request: Request) {
  if (activeRenders >= MAX_CONCURRENT_RENDERS) {
    return Response.json({ detail: '当前生成分享图的人较多，请稍后再试' }, { status: 429, headers: { 'Retry-After': '5' } })
  }
  activeRenders += 1
  try {
    const raw = await request.text()
    if (raw.length > MAX_BODY_BYTES) {
      return Response.json({ detail: '分享数据过大' }, { status: 413 })
    }
    let data: PosterData
    try {
      data = JSON.parse(raw) as PosterData
    } catch {
      return Response.json({ detail: '分享数据格式不正确' }, { status: 400 })
    }
    // 生产包可能把 frontend/ 内容扁平部署到 cwd；本地也可能从仓库根目录启动。
    const frontendRoot = resolvePosterFrontendRoot(process.cwd())
    const rendererPath = path.join(frontendRoot, ...RENDERER_PARTS)
    const imported = await import(/* webpackIgnore: true */ pathToFileURL(rendererPath).href)
    const renderer = (imported.default || imported) as PosterRenderer
    const png = await renderer.generateMobileV969x16Poster(data)
    return new Response(new Uint8Array(png), {
      headers: {
        'Content-Type': 'image/png',
        'Cache-Control': 'no-store',
      },
    })
  } catch (error) {
    console.error('[share-poster] generation failed', error)
    return Response.json({
      detail: '分享长图生成失败',
      ...(process.env.NODE_ENV === 'development' && error instanceof Error ? { debug: error.message } : {}),
    }, { status: 500 })
  } finally {
    activeRenders -= 1
  }
}
