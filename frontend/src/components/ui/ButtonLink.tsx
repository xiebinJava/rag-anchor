import { Link, type LinkProps } from 'react-router-dom'
export function ButtonLink({
  variant = 'secondary',
  className = '',
  ...props
}: LinkProps & { variant?: 'primary' | 'secondary' | 'ghost' }) {
  return (
    <Link
      {...props}
      className={`ui-button ui-button-link ui-button--${variant} ${className}`.trim()}
    />
  )
}
