import { useEffect, useId, useRef, type ReactNode } from 'react'
import { X } from 'lucide-react'
import { Button } from './Button'
export function Modal({
  open,
  onClose,
  title,
  children,
  footer,
  dismissible = true,
  className = '',
}: {
  open: boolean
  onClose: () => void
  title: string
  children: ReactNode
  footer?: ReactNode
  dismissible?: boolean
  className?: string
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const previousFocus = useRef<HTMLElement | null>(null)
  const titleId = useId()
  useEffect(() => {
    const dialog = ref.current
    if (!dialog) return
    if (open && !dialog.open) {
      previousFocus.current =
        document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null
      dialog.showModal()
    }
    if (!open && dialog.open) {
      dialog.close()
      previousFocus.current?.focus()
    }
  }, [open])
  useEffect(
    () => () => {
      if (previousFocus.current?.isConnected) previousFocus.current.focus()
    },
    [],
  )
  return (
    <dialog
      ref={ref}
      className={`ui-modal ${className}`.trim()}
      aria-labelledby={titleId}
      onCancel={(event) => {
        event.preventDefault()
        if (dismissible) onClose()
      }}
      onClose={() => {
        if (open && dismissible) onClose()
      }}
      onClick={(event) => {
        if (event.target !== event.currentTarget || !dismissible) return
        const b = event.currentTarget.getBoundingClientRect()
        if (
          event.clientX < b.left ||
          event.clientX > b.right ||
          event.clientY < b.top ||
          event.clientY > b.bottom
        )
          onClose()
      }}
    >
      <header className="ui-modal__header">
        <h2 id={titleId}>{title}</h2>
        <Button
          variant="ghost"
          className="ui-button--icon"
          aria-label="关闭弹窗"
          disabled={!dismissible}
          onClick={onClose}
        >
          <X size={18} aria-hidden="true" />
        </Button>
      </header>
      <div className="ui-modal__body">{children}</div>
      {footer && <footer className="ui-modal__footer">{footer}</footer>}
    </dialog>
  )
}
