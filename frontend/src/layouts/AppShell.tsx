import { useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Menu, Moon, Sun } from 'lucide-react'
import { useTheme } from '@/contexts/ThemeContext'
import { Button, Modal } from '@/components/ui'
import { BrandMark } from '@/components/branding/BrandMark'

export function AppShell({
  children,
  sidebar,
  actions,
}: {
  children: ReactNode
  sidebar?: ReactNode
  actions?: ReactNode
}) {
  const { theme, toggleTheme } = useTheme()
  const [navOpen, setNavOpen] = useState(false)
  return (
    <div className="app-shell">
      <a className="skip-link" href="#main-content">
        跳到主要内容
      </a>
      <header className="topbar">
        <div className="topbar__brand">
          {sidebar && (
            <Button
              variant="ghost"
              className="mobile-menu ui-button--icon"
              aria-label="打开导航"
              onClick={() => setNavOpen(true)}
            >
              <Menu size={18} aria-hidden="true" />
            </Button>
          )}
          <Link className="brand" to="/" aria-label="RAGAnchor 首页">
            <BrandMark className="brand__mark" decorative />
            <span className="brand__copy">
              <strong>RAGAnchor</strong>
              <span>知识检索工作台</span>
            </span>
          </Link>
        </div>
        <div className="topbar__actions">
          <Button
            variant="ghost"
            className="ui-button--icon"
            aria-label={theme === 'light' ? '切换深色模式' : '切换浅色模式'}
            onClick={toggleTheme}
          >
            {theme === 'light' ? (
              <Moon size={18} aria-hidden="true" />
            ) : (
              <Sun size={18} aria-hidden="true" />
            )}
          </Button>
          {actions}
        </div>
      </header>
      <div className="app-layout">
        {sidebar && (
          <aside className="sidebar" aria-label="应用导航">
            {sidebar}
          </aside>
        )}
        <main className="main-content" id="main-content" tabIndex={-1}>
          {children}
        </main>
      </div>
      {sidebar && (
        <Modal
          open={navOpen}
          title="应用导航"
          onClose={() => setNavOpen(false)}
          className="mobile-nav"
        >
          <div
            onClick={(event) => {
              if (event.target instanceof Element && event.target.closest('a'))
                setNavOpen(false)
            }}
          >
            {sidebar}
          </div>
        </Modal>
      )}
    </div>
  )
}
