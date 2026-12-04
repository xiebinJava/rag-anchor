import type { HTMLAttributes } from 'react'

export function SurfaceCard({
  className = '',
  highlighted = false,
  ...props
}: HTMLAttributes<HTMLElement> & { highlighted?: boolean }) {
  return (
    <section
      {...props}
      className={`ui-card${highlighted ? ' ui-card--highlighted' : ''} ${className}`.trim()}
    />
  )
}
