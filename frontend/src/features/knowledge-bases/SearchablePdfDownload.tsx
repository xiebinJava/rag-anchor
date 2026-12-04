import { useEffect, useRef, useState } from 'react'
import { Button, InlineNotice } from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import { errorMessage } from './requestErrors'
import styles from './KnowledgeBaseDetail.module.css'

export function SearchablePdfDownload({
  load,
  disabled = false,
}: {
  load: (signal: AbortSignal) => Promise<Blob>
  disabled?: boolean
}) {
  const request = useRef<AbortController | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => () => request.current?.abort(), [])

  async function download() {
    if (request.current || disabled) return
    const controller = new AbortController()
    request.current = controller
    setPending(true)
    setError('')
    try {
      const content = await load(controller.signal)
      if (controller.signal.aborted) return
      const url = URL.createObjectURL(content)
      try {
        const link = document.createElement('a')
        link.href = url
        link.download = 'searchable.pdf'
        link.click()
      } finally {
        window.setTimeout(() => URL.revokeObjectURL(url), 0)
      }
    } catch (error) {
      if (!controller.signal.aborted)
        setError(
          error instanceof ApiError && error.status === 404
            ? '文字版 PDF 已不可下载。'
            : error instanceof ApiError && error.status === 503
              ? '下载服务暂不可用，请稍后重试。'
              : errorMessage(error),
        )
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  return (
    <div className={styles.content}>
      <Button
        loading={pending}
        disabled={disabled}
        onClick={() => void download()}
      >
        下载文字版 PDF
      </Button>
      {error && <InlineNotice tone="danger">{error}</InlineNotice>}
    </div>
  )
}
