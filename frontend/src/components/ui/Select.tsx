import type { SelectHTMLAttributes } from 'react'
import { Field, useField, type FieldProps } from './Field'
type Props = SelectHTMLAttributes<HTMLSelectElement> &
  FieldProps & {
    options: { label: string; value: string; disabled?: boolean }[]
  }
export function Select({
  label,
  hint,
  error,
  id,
  options,
  className = '',
  hideLabel,
  'aria-describedby': describedBy,
  'aria-invalid': invalid,
  ...props
}: Props) {
  const field = useField({ label, hint, error, id }, describedBy)
  return (
    <Field
      label={label}
      hint={hint}
      error={error}
      id={field.id}
      messageId={field.messageId}
      hideLabel={hideLabel}
    >
      <select
        {...props}
        id={field.id}
        className={`ui-select ${className}`.trim()}
        aria-invalid={error ? true : invalid}
        aria-describedby={field.describedBy}
      >
        {options.map((option) => (
          <option
            key={option.value}
            value={option.value}
            disabled={option.disabled}
          >
            {option.label}
          </option>
        ))}
      </select>
    </Field>
  )
}
