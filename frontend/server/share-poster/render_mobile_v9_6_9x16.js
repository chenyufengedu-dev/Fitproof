const fs = require('node:fs')
const path = require('node:path')
const { randomUUID } = require('node:crypto')
const { pathToFileURL } = require('node:url')
const { renderMobileV94CompactTemplate } = require('./render_mobile_v9_4_compact')

const OVERRIDE_STYLESHEET = '<link rel="stylesheet" href="poster_mobile_v9_6_9x16.css" />'
const REPORT_QR = '<img class="qr qr-image" src="assets/fitproof-report-qr.jpg" alt="扫码打开 FitProof" />'

function renderMobileV969x16Template(data) {
  return renderMobileV94CompactTemplate(data)
    .replace('</head>', `  ${OVERRIDE_STYLESHEET}\n</head>`)
    .replace(/<div class="qr">[\s\S]*?<\/div>/, REPORT_QR)
    // 二维码固定指向网站首页，扫码看不到这份报告，不能写成「查看完整报告」
    .replace('<strong>查看完整核验 →</strong>', '<strong>核验你看到的健康说法 →<small>内容由 AI 生成，不构成医疗建议</small></strong>')
    .replace('扫码查看<br>完整报告', '扫码打开<br>FitProof')
    .replaceAll('<img class="action-arrow" src="assets/arrowhead.svg" alt="" />', '')
    .replace('<div class="section-heading"><h2>重点核验</h2></div>', '<div class="section-heading"><h2>视频解析出的重点说法</h2><span>AI 整理 · 标注视频时间</span></div>')
    .replaceAll('<div class="claim-content"><p class="quote">', '<div class="claim-content"><span class="quote-source">视频说法（AI 整理）</span><p class="quote">')
    .replaceAll('<b>科学结论</b>', '<b>核验结论</b>')
    .replace('AI 核验完成', '核验已完成')
    .replace('<div class="tagline"><strong>让 AI 替你多看一步</strong><span>识别视频里的健康误导</span></div>', '<div class="tagline"><strong>把视频说法看清楚</strong><span>标注时间 · 对照依据</span></div>')
}

// 浏览器整进程复用：启动一次 Chromium 要 1~3 秒、占几百 MB 内存，每次请求都重开
// 在 2 核 4G 的服务器上并发几次就会卡死。这里常驻一个，每张图只开一个轻量的 context。
let browserPromise = null

async function getBrowser() {
  if (browserPromise) {
    const browser = await browserPromise.catch(() => null)
    if (browser && browser.isConnected()) return browser
    browserPromise = null
  }
  const { chromium } = require('playwright')
  // --no-sandbox 必需：Linux 服务器以 root 跑时，Chromium 不加此参会拒绝启动（本地 Windows 无影响）
  const args = ['--no-sandbox', '--disable-setuid-sandbox']
  // 优先用 Playwright 自带的 Chromium（服务器上用 `npx playwright install --with-deps chromium` 安装）；
  // 没装时退回本机已有的 Chrome，省得本地开发还要额外下载一个浏览器。
  browserPromise = chromium.launch({ headless: true, args })
    .catch((error) => chromium.launch({ headless: true, args, channel: process.env.POSTER_BROWSER_CHANNEL || 'chrome' })
      .catch(() => { throw error }))
  const browser = await browserPromise
  browser.on('disconnected', () => { browserPromise = null })
  return browser
}

async function generateMobileV969x16Poster(data, options = {}) {
  const file = path.join(__dirname, `.mobile-v96-9x16-${randomUUID()}.html`)
  let context
  try {
    fs.writeFileSync(file, renderMobileV969x16Template(data), 'utf8')
    const browser = await getBrowser()
    context = await browser.newContext({ viewport: { width: 900, height: 1600 }, deviceScaleFactor: 1 })
    const page = await context.newPage()
    await page.goto(pathToFileURL(file).href, { waitUntil: 'networkidle', timeout: 20000 })
    await page.evaluate(async () => { if (document.fonts?.ready) await document.fonts.ready })
    return await page.locator('.poster').screenshot({ path: options.outputPath, type: 'png', timeout: 20000 })
  } finally {
    if (context) await context.close().catch(() => undefined)
    fs.rmSync(file, { force: true })
  }
}

async function closePosterBrowser() {
  const browser = browserPromise ? await browserPromise.catch(() => null) : null
  browserPromise = null
  if (browser) await browser.close().catch(() => undefined)
}

if (require.main === module) {
  const chunks = []
  process.stdin.on('data', (chunk) => chunks.push(chunk))
  process.stdin.on('end', () => generateMobileV969x16Poster(JSON.parse(Buffer.concat(chunks).toString('utf8')))
    .then((png) => process.stdout.write(png))
    .catch((error) => { process.stderr.write(`${error.stack || error}\n`); process.exitCode = 1 })
    .finally(() => closePosterBrowser()))
}

module.exports = { renderMobileV969x16Template, generateMobileV969x16Poster, closePosterBrowser }
