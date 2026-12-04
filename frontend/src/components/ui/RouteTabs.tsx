import type { ReactNode } from 'react'
import { NavLink } from 'react-router-dom'
export function RouteTabs({
  label,
  items,
}: {
  label: string
  items: {
    to: string
    label: string
    icon?: ReactNode
    active?: boolean
    end?: boolean
  }[]
}) {
  return (
    <nav className="ui-route-tabs" aria-label={label}>
      {items.map((item) => (
        <NavLink
          key={item.to}
          to={item.to}
          end={item.end}
          aria-current={item.active ? 'page' : undefined}
          className={({ isActive }) =>
            `ui-route-tabs__link ${isActive || item.active ? 'ui-route-tabs__link--active' : ''}`
          }
        >
          {item.icon && <span aria-hidden="true">{item.icon}</span>}
          {item.label}
        </NavLink>
      ))}
    </nav>
  )
}
