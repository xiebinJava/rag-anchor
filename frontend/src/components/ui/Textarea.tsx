import { useState, type TextareaHTMLAttributes } from 'react'
import { Field, useField, type FieldProps } from './Field'
type Props = Omit<TextareaHTMLAttributes<HTMLTextAreaElement>, 'maxLength'> &
  FieldProps & { showCount?: boolean } & (
    | { maxLength?: number; codePointLimit?: never }
    | { maxLength?: never; codePointLimit: number }
  )
export function Textarea({
  label,
  hint,
  error,
  id,
  value,
  defaultValue,
  onChange,
  maxLength,
  codePointLimit,
  showCount = false,
  className = '',
  'aria-describedby': describedBy,
  'aria-invalid': invalid,
  ...props
}: Props) {
  const field = useField({ label, hint, error, id }, describedBy)
  const countLength = (text: string) =>
    codePointLimit === undefined ? text.length : Array.from(text).length
  const [uncontrolledValue, setUncontrolledValue] = useState(() =>
    String(defaultValue ?? ''),
  )
  const limit = codePointLimit ?? maxLength
  const counted = showCount && limit !== undefined
  const countId = `${field.id}-count`
  return (
    <Field
      label={label}
      hint={hint}
      error={error}
      id={field.id}
      messageId={field.messageId}
    >
      <div className="ui-textarea-wrap">
        <textarea
          {...props}
          id={field.id}
          value={value}
          defaultValue={defaultValue}
          maxLength={maxLength}
          className={`ui-textarea ${counted ? 'ui-textarea--counted' : ''} ${className}`.trim()}
          aria-invalid={error ? true : invalid}
          aria-describedby={
            [field.describedBy, counted ? countId : undefined]
              .filter(Boolean)
              .join(' ') || undefined
          }
          onChange={(event) => {
            if (value === undefined)
              setUncontrolledValue(event.currentTarget.value)
            onChange?.(event)
          }}
        />
        {counted && (
          <span id={countId} className="ui-textarea-count">
            {countLength(String(value ?? uncontrolledValue))} / {limit}
          </span>
        )}
      </div>
    </Field>
  )
}
