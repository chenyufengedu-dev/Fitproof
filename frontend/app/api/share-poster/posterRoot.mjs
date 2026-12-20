import { existsSync } from 'node:fs'
import path from 'node:path'

// 渲染器是服务器端代码，放在 server/ 而不是 public/：public 下的文件任何人都能直接下载。
export const RENDERER_PARTS = [
  'server',
  'share-poster',
  'render_mobile_v9_6_9x16.js',
]

/** Resolve both flattened deployments and repository-root development starts. */
export function resolvePosterFrontendRoot(cwd, exists = existsSync) {
  const candidates = [cwd, path.join(cwd, 'frontend')]
  return candidates.find((candidate) => exists(path.join(candidate, ...RENDERER_PARTS))) || cwd
}
