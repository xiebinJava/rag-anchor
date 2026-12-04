import type { ReactNode } from 'react'
import { AlertCircle, FolderOpen, LoaderCircle } from 'lucide-react'
export function FeedbackState({
  kind,
  title,
  description,
  action,
}: {
  kind: 'loading' | 'empty' | 'error'
  title: string
  description?: string
  action?: ReactNode
}) {
  const Icon =
    kind === 'loading'
      ? LoaderCircle
      : kind === 'error'
        ? AlertCircle
        : FolderOpen
  return (
    <div
      className={`ui-feedback ui-feedback--${kind}`}
      role={kind === 'error' ? 'alert' : 'status'}
    >
      <span className="ui-feedback__icon" aria-hidden="true">
        <Icon
          size={25}
          className={kind === 'loading' ? 'ui-spinner' : undefined}
        />
      </span>
      <div>
        <h2>{title}</h2>
        {description && <p>{description}</p>}
      </div>
      {action}
    </div>
  )
}
export function InlineNotice({
  children,
  action,
  tone = 'info',
}: {
  children: ReactNode
  action?: ReactNode
  tone?: 'info' | 'danger'
}) {
  return (
    <div
      className={`ui-notice ui-notice--${tone}`}
      role={tone === 'danger' ? 'alert' : 'status'}
    >
      <span>{children}</span>
      {action}
    </div>
  )
}
