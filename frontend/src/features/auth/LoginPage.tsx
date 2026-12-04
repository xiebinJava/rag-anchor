import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Navigate } from 'react-router-dom'
import { AlertCircle, ArrowRight, Eye, EyeOff } from 'lucide-react'
import { BrandMark } from '@/components/branding/BrandMark'
import { Button, Input } from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import { useAuth } from './AuthProvider'
import styles from './LoginPage.module.css'

export function LoginPage() {
  const { session, signIn } = useAuth()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [fieldErrors, setFieldErrors] = useState<{
    username?: string
    password?: string
  }>({})
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (request.current) return
    const errors = {
      username: username.trim() ? undefined : '请输入用户名',
      password: password ? undefined : '请输入密码',
    }
    setFieldErrors(errors)
    setError('')
    if (errors.username || errors.password) {
      const control = event.currentTarget.elements.namedItem(
        errors.username ? 'username' : 'password',
      )
      if (control instanceof HTMLInputElement) control.focus()
      return
    }
    const controller = new AbortController()
    request.current = controller
    setPending(true)
    try {
      await signIn({ username: username.trim(), password }, controller.signal)
    } catch (failure) {
      if (controller.signal.aborted) return
      setError(
        failure instanceof ApiError && failure.status === 401
          ? '用户名或密码不正确，请重试。'
          : failure instanceof ApiError && failure.status === 429
            ? '尝试次数过多，请稍后再登录。'
            : '暂时无法登录，请检查服务连接后重试。',
      )
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  if (session) return <Navigate to="/" replace />
  return (
    <section className={styles.page} aria-labelledby="login-title">
      <div className={styles.card}>
        <header className={styles.header}>
          <BrandMark className={styles.mark} decorative />
          <h1 id="login-title">管理员登录</h1>
          <p>登录 RAGAnchor，管理你的知识与检索服务。</p>
        </header>
        <form
          className={styles.form}
          onSubmit={(event) => void handleSubmit(event)}
          noValidate
          aria-busy={pending}
        >
          {error && (
            <div className={styles.error} role="alert">
              <AlertCircle size={16} aria-hidden="true" />
              <span>{error}</span>
            </div>
          )}
          <Input
            label="用户名"
            name="username"
            value={username}
            onChange={(event) => {
              setUsername(event.target.value)
              setFieldErrors((current) => ({ ...current, username: undefined }))
            }}
            placeholder="请输入用户名"
            autoComplete="username"
            autoCapitalize="none"
            spellCheck={false}
            maxLength={128}
            required
            controlSize="large"
            disabled={pending}
            error={fieldErrors.username}
          />
          <Input
            label="密码"
            name="password"
            type={showPassword ? 'text' : 'password'}
            value={password}
            onChange={(event) => {
              setPassword(event.target.value)
              setFieldErrors((current) => ({ ...current, password: undefined }))
            }}
            placeholder="请输入密码"
            autoComplete="current-password"
            maxLength={256}
            required
            controlSize="large"
            disabled={pending}
            error={fieldErrors.password}
            endAdornment={
              <Button
                variant="ghost"
                className="ui-button--icon"
                aria-label={showPassword ? '隐藏密码' : '显示密码'}
                aria-pressed={showPassword}
                disabled={pending}
                onClick={() => setShowPassword((value) => !value)}
              >
                {showPassword ? (
                  <EyeOff size={17} aria-hidden="true" />
                ) : (
                  <Eye size={17} aria-hidden="true" />
                )}
              </Button>
            }
          />
          <Button
            variant="primary"
            size="large"
            type="submit"
            loading={pending}
            className={styles.submit}
          >
            {pending ? '正在登录…' : '登录'}
            {!pending && <ArrowRight size={16} aria-hidden="true" />}
          </Button>
        </form>
        <p className={styles.hint}>请使用已创建的管理员账号登录</p>
      </div>
      <p className={styles.footer}>RAGAnchor · 让每个答案都有依据</p>
    </section>
  )
}
