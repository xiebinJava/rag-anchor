export function retrievalStrategyLabel(strategy: string | undefined) {
  return strategy === 'subqueries-v1' ? '子问题召回' : '原问题检索'
}

export const rateLabels = {
  document_hit: '文档命中率',
  evidence_hit: '完整证据命中率',
  citation_valid: '引用校验通过率',
  citation_evidence_hit: '必需证据引用覆盖率',
  no_answer_correct: '无答案正确率',
}

const formatter = new Intl.NumberFormat('zh-CN', {
  style: 'percent',
  maximumFractionDigits: 1,
})

export function formatPercent(value: number | null) {
  return value === null ? '—' : formatter.format(value)
}
