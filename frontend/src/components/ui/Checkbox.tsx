import { useId, type InputHTMLAttributes } from 'react'
export function Checkbox({
  label,
  id,
  hideLabel = false,
  className = '',
  ...props
}: Omit<InputHTMLAttributes<HTMLInputElement>, 'type'> & {
  label: string
  hideLabel?: boolean
}) {
  const generated = useId()
  return (
    <label
      className={
        'ui-checkbox' + (hideLabel ? ' ui-checkbox--label-hidden' : '')
      }
      htmlFor={id || generated}
    >
      <input
        {...props}
        type="checkbox"
        id={id || generated}
        className={className}
      />
      <span className={hideLabel ? 'visually-hidden' : undefined}>{label}</span>
    </label>
  )
}
