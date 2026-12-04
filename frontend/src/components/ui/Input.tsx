import type { InputHTMLAttributes, ReactNode } from 'react'
import { Field, useField, type FieldProps } from './Field'
export type InputProps = Omit<InputHTMLAttributes<HTMLInputElement>, 'size'> &
  FieldProps & {
    controlSize?: 'default' | 'large'
    endAdornment?: ReactNode
    startAdornment?: ReactNode
  }
export function Input({
  label,
  hint,
  error,
  id,
  className = '',
  controlSize = 'default',
  endAdornment,
  startAdornment,
  hideLabel,
  'aria-describedby': describedBy,
  'aria-invalid': invalid,
  ...props
}: InputProps) {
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
      <div className="ui-input-wrap">
        {startAdornment && (
          <span className="ui-input-start" aria-hidden="true">
            {startAdornment}
          </span>
        )}
        <input
          {...props}
          id={field.id}
          className={`ui-input ${controlSize === 'large' ? 'ui-input--large' : ''} ${endAdornment ? 'ui-input--adorned' : ''} ${startAdornment ? 'ui-input--start-adorned' : ''} ${className}`.trim()}
          aria-invalid={error ? true : invalid}
          aria-describedby={field.describedBy}
        />
        {endAdornment && <span className="ui-input-end">{endAdornment}</span>}
      </div>
    </Field>
  )
}
