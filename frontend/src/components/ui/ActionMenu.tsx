import {
  useEffect,
  useId,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from 'react'
import { MoreHorizontal } from 'lucide-react'
import { Button } from './Button'

type Action = {
  id: string
  label: string
  icon?: ReactNode
  tone?: 'neutral' | 'danger'
  disabled?: boolean
  onSelect: () => void
}

export function ActionMenu({
  label,
  actions,
}: {
  label: string
  actions: Action[]
}) {
  const [open, setOpen] = useState(false)
  const root = useRef<HTMLDivElement>(null)
  const initialFocus = useRef<'first' | 'last'>('first')
  const menuId = useId()

  function items() {
    return Array.from(
      root.current?.querySelectorAll<HTMLButtonElement>(
        'button[role="menuitem"]:not(:disabled)',
      ) ?? [],
    )
  }
  function focusTrigger() {
    root.current?.querySelector<HTMLButtonElement>(':scope > button')?.focus()
  }
  function closeAndRestore() {
    setOpen(false)
    focusTrigger()
  }
  function showMenu(edge: 'first' | 'last') {
    initialFocus.current = edge
    if (open) {
      const buttons = items()
      buttons[edge === 'last' ? buttons.length - 1 : 0]?.focus()
    } else setOpen(true)
  }

  useEffect(() => {
    if (!open) return
    const buttons = items()
    const target =
      buttons[initialFocus.current === 'last' ? buttons.length - 1 : 0]
    if (target) target.focus()
    else root.current?.querySelector<HTMLElement>('[role="menu"]')?.focus()
    function outside(event: PointerEvent) {
      if (event.target instanceof Node && !root.current?.contains(event.target))
        setOpen(false)
    }
    document.addEventListener('pointerdown', outside)
    return () => document.removeEventListener('pointerdown', outside)
  }, [open])

  function navigate(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key === 'Escape') {
      event.preventDefault()
      event.stopPropagation()
      closeAndRestore()
      return
    }
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
    event.preventDefault()
    const buttons = items()
    if (!buttons.length) return
    const current = buttons.findIndex(
      (button) => button === document.activeElement,
    )
    const next =
      event.key === 'Home'
        ? 0
        : event.key === 'End'
          ? buttons.length - 1
          : (current + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) %
            buttons.length
    buttons[next]?.focus()
  }

  return (
    <div
      ref={root}
      className="ui-action-menu"
      onBlur={(event) => {
        if (
          !(event.relatedTarget instanceof Node) ||
          !event.currentTarget.contains(event.relatedTarget)
        )
          setOpen(false)
      }}
    >
      <Button
        variant="ghost"
        className="ui-button--icon"
        aria-label={label}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        onClick={() => (open ? closeAndRestore() : showMenu('first'))}
        onKeyDown={(event) => {
          if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
          event.preventDefault()
          showMenu(event.key === 'ArrowUp' ? 'last' : 'first')
        }}
      >
        <MoreHorizontal size={18} aria-hidden="true" />
      </Button>
      {open && (
        <div
          id={menuId}
          role="menu"
          aria-label={label}
          className="ui-action-menu__panel"
          tabIndex={-1}
          onKeyDown={navigate}
        >
          {actions.map((action) => (
            <Button
              key={action.id}
              role="menuitem"
              tabIndex={-1}
              variant="ghost"
              className={`ui-action-menu__item ${action.tone === 'danger' ? 'ui-action-menu__item--danger' : ''}`}
              disabled={action.disabled}
              onClick={() => {
                closeAndRestore()
                action.onSelect()
              }}
            >
              {action.icon}
              {action.label}
            </Button>
          ))}
        </div>
      )}
    </div>
  )
}
