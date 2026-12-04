import type { ReactNode } from 'react'
export function PageHeader({
  id,
  eyebrow,
  title,
  description,
  actions,
  compact = false,
}: {
  id?: string
  eyebrow?: string
  title: string
  description?: string
  actions?: ReactNode
  compact?: boolean
}) {
  return (
    <header
      className={`page-header ${compact ? 'page-header--compact' : ''}`.trim()}
    >
      <div className="page-header__copy">
        {eyebrow && <p className="eyebrow">{eyebrow}</p>}
        <h1 id={id}>{title}</h1>
        {description && <p>{description}</p>}
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </header>
  )
}
