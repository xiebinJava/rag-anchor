import { LoaderCircle } from 'lucide-react'
import type { ButtonHTMLAttributes } from 'react'

type Props = ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: 'primary' | 'secondary' | 'ghost' | 'danger'
  size?: 'default' | 'large'
  loading?: boolean
}
export function Button({
  variant = 'secondary',
  size = 'default',
  loading = false,
  disabled,
  type = 'button',
  className = '',
  children,
  ...props
}: Props) {
  return (
    <button
      {...props}
      type={type}
      disabled={disabled || loading}
      aria-busy={loading || undefined}
      className={`ui-button ui-button--${variant} ${size === 'large' ? 'ui-button--large' : ''} ${className}`.trim()}
    >
      {loading && (
        <LoaderCircle size={16} className="ui-spinner" aria-hidden="true" />
      )}
      {children}
    </button>
  )
}
