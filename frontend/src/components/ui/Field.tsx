import { useId, type ReactNode } from 'react'
export type FieldProps = {
  label: string
  hint?: string
  error?: string
  id?: string
  hideLabel?: boolean
}
export function useField(
  { id, hint, error }: FieldProps,
  describedBy?: string,
) {
  const generated = useId()
  const fieldId = id || generated
  return {
    id: fieldId,
    messageId: `${fieldId}-message`,
    describedBy:
      [describedBy, error || hint ? `${fieldId}-message` : undefined]
        .filter(Boolean)
        .join(' ') || undefined,
  }
}
export function Field({
  label,
  hint,
  error,
  id,
  messageId,
  hideLabel,
  children,
}: FieldProps & { id: string; messageId: string; children: ReactNode }) {
  return (
    <div className="ui-field">
      <label htmlFor={id} className={hideLabel ? 'visually-hidden' : undefined}>
        {label}
      </label>
      {children}
      {(error || hint) && (
        <p
          id={messageId}
          role={error ? 'alert' : undefined}
          className={error ? 'ui-field__error' : 'ui-field__hint'}
        >
          {error || hint}
        </p>
      )}
    </div>
  )
}
