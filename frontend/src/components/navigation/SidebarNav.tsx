import { NavLink } from 'react-router-dom'
import type { ReactNode } from 'react'

type NavSection = {
  label: string
  items: { label: string; to: string; icon?: ReactNode; end?: boolean }[]
}

/** Navigation content is provided by the caller, never invented by the shell. */
export function SidebarNav({ sections }: { sections: NavSection[] }) {
  return (
    <nav aria-label="主要导航">
      {sections
        .filter((section) => section.items.length > 0)
        .map((section) => (
          <section className="nav-section" key={section.label}>
            <h2>{section.label}</h2>
            {section.items.map((item) => (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.end}
                className={({ isActive }) =>
                  `sidebar-link${isActive ? ' sidebar-link--active' : ''}`
                }
              >
                {item.icon && <span aria-hidden="true">{item.icon}</span>}
                <span>{item.label}</span>
              </NavLink>
            ))}
          </section>
        ))}
    </nav>
  )
}
