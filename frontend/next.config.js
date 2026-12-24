/** @type {import('next').NextConfig} */
module.exports = {
  // 页面不用 next/image。关掉它的图片优化接口（/_next/image），Next 的多个严重漏洞都出在那里。
  images: { unoptimized: true },
}
