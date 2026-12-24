/**
 * 一条结论算「能信、要留意、别照做」里的哪一档。印章、总结卡、「我的」统计和分享图都用这一份。
 * 绿色只留给「可以照着信」：不建议采纳、证据不足就算风险低，也不能显示成绿色。
 */
function verdictTone(verdict, riskLevel) {
  const text = String(verdict || '')
  const risk = String(riskLevel || '')
  if (!text && !risk) return 'unknown'
  if (/高/.test(risk)) return 'bad'
  // 报告里会显示成「证据不足，不建议采纳」：是还没有定论，不是已经证明不对
  if (/证据不足/.test(text)) return 'caution'
  if (/高风险|不可信|不建议|错误|误导|夸大/.test(text)) return 'bad'
  if (/中/.test(risk) || !/可信|可行|公认|低风险/.test(text)) return 'caution'
  return 'good'
}

module.exports = { verdictTone }
