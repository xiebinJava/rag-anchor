import type { ReactNode } from 'react'

export function MetricCard({
  label,
  value,
  icon,
}: {
  label: string
  value: ReactNode
  icon: ReactNode
}) {
  return (
    <div className="ui-card ui-metric" role="group" aria-label={label}>
      <div className="ui-metric__copy">
        <p>{label}</p>
        <strong className="ui-number">{value}</strong>
      </div>
      <span className="ui-metric__icon" aria-hidden="true">
        {icon}
      </span>
    </div>
  )
}
