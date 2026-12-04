import { RouteTabs } from '@/components/ui'

export function EvaluationTabs() {
  return (
    <RouteTabs
      label="质量评测"
      items={[
        { to: '/evaluation', label: '评测集', end: true },
        { to: '/evaluation/runs', label: '评测记录' },
        { to: '/evaluation/compare', label: '运行对比' },
        { to: '/evaluation/feedback', label: '待复核' },
      ]}
    />
  )
}
