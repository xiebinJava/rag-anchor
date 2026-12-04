import { useEffect, useRef, useState } from 'react'
import { Button, ButtonLink, InlineNotice, Modal } from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import { withdrawDocumentReparse } from './api'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { errorMessage, isUncertainWrite } from './requestErrors'
import styles from './KnowledgeBaseDetail.module.css'

export function DocumentReparseCandidateActions({
  documentId,
  revisionId,
  reparseId,
  disabled,
  onWithdrawn,
  onRefresh,
}: {
  documentId: string
  revisionId: string
  reparseId: string
  disabled: boolean
  onWithdrawn: () => void
  onRefresh: () => void
}) {
  const { base } = useKnowledgeBaseDetail()
  const [open, setOpen] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [needsRefresh, setNeedsRefresh] = useState(false)
  const inFlight = useRef<AbortController | null>(null)
  useEffect(() => () => inFlight.current?.abort(), [])

  function close() {
    if (inFlight.current) return
    setOpen(false)
    if (needsRefresh) onRefresh()
  }

  async function withdraw() {
    if (disabled || needsRefresh || inFlight.current) return
    const controller = new AbortController()
    inFlight.current = controller
    setPending(true)
    setError('')
    try {
      const result = await withdrawDocumentReparse(
        documentId,
        reparseId,
        controller.signal,
      )
      if (controller.signal.aborted) return
      if (result.revision_id !== revisionId || result.status !== 'inactive')
        throw new Error('Invalid withdraw response')
      setOpen(false)
      onWithdrawn()
    } catch (failure) {
      if (controller.signal.aborted) return
      const uncertain = isUncertainWrite(failure)
      setNeedsRefresh(
        uncertain ||
          (failure instanceof ApiError &&
            [404, 409].includes(failure.status ?? 0)),
      )
      setError(
        uncertain
          ? '撤回结果尚未确认，请刷新文档核对。'
          : errorMessage(failure),
      )
    } finally {
      inFlight.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  return (
    <>
      <InlineNotice
        action={
          !disabled && (
            <div className={styles.actions}>
              <Button
                onClick={() => {
                  setNeedsRefresh(false)
                  setError('')
                  setOpen(true)
                }}
              >
                撤回待发布版本
              </Button>
              <ButtonLink
                to={`${base}/indexes?reparse=${encodeURIComponent(reparseId)}`}
              >
                前往索引发布
              </ButtonLink>
            </div>
          )
        }
      >
        该版本待发布。请检查下方分片，再确认是否发布。
      </InlineNotice>
      <Modal
        open={open}
        title="撤回待发布版本"
        dismissible={!pending}
        onClose={close}
        footer={
          <>
            <Button disabled={pending} onClick={close}>
              {needsRefresh ? '关闭并刷新' : '取消'}
            </Button>
            {!needsRefresh && (
              <Button
                variant="primary"
                disabled={disabled}
                loading={pending}
                onClick={() => void withdraw()}
              >
                确认撤回
              </Button>
            )}
          </>
        }
      >
        <div className={styles.content}>
          <p>撤回后仍可在版本记录中查看分片。该版本的发布资格将失效。</p>
          {error && <InlineNotice tone="danger">{error}</InlineNotice>}
        </div>
      </Modal>
    </>
  )
}
