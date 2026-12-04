import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Button, ButtonLink, InlineNotice, Modal } from '@/components/ui'
import { publishDocumentIndex, type DocumentItem } from './api'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { errorMessage, isUncertainWrite } from './requestErrors'
import styles from './KnowledgeBaseDetail.module.css'

export function DocumentIndexAction({
  document,
  disabled,
  revisionId,
  uncertain,
  onUncertainChange,
}: {
  document: DocumentItem
  disabled: boolean
  revisionId: string | null
  uncertain: boolean
  onUncertainChange: (uncertain: boolean) => void
}) {
  const { base } = useKnowledgeBaseDetail()
  const navigate = useNavigate()
  const [open, setOpen] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])

  async function confirm() {
    if (request.current || disabled || uncertain) return
    const controller = new AbortController()
    request.current = controller
    setPending(true)
    setError('')
    onUncertainChange(true)
    try {
      const job = await publishDocumentIndex(
        document.id,
        revisionId,
        controller.signal,
      )
      if (controller.signal.aborted) return
      if (
        job.kind !== 'publish_document_index' ||
        job.document_id !== document.id ||
        job.knowledge_base_id !== document.knowledge_base_id ||
        (revisionId !== null && job.target_revision_id !== revisionId)
      )
        throw new Error('Invalid document publication receipt')
      onUncertainChange(false)
      setOpen(false)
      navigate(`${base}/jobs?job=${encodeURIComponent(job.id)}`)
    } catch (failure) {
      if (controller.signal.aborted) return
      const unknown = isUncertainWrite(failure)
      onUncertainChange(unknown)
      if (!unknown) setError(errorMessage(failure))
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  const notice =
    uncertain && !pending
      ? '解析任务的提交结果尚未确认，请先到任务页核对。'
      : error
  return (
    <>
      <Button
        variant="ghost"
        disabled={disabled}
        onClick={() => {
          setError('')
          setOpen(true)
        }}
      >
        启动解析
      </Button>
      {open && (
        <Modal
          open
          title="启动解析"
          dismissible={!pending}
          onClose={() => setOpen(false)}
          footer={
            <>
              <Button disabled={pending} onClick={() => setOpen(false)}>
                取消
              </Button>
              <Button
                variant="primary"
                loading={pending}
                disabled={disabled || uncertain}
                onClick={() => void confirm()}
              >
                确认启动
              </Button>
            </>
          }
        >
          <div className={styles.content}>
            <p className={styles.breakWord}>
              只为“{document.title}”的分片生成向量，其他已发布文档沿用现有向量。
            </p>
            <p className={styles.muted}>任务成功后，此文档可用于召回和问答。</p>
            {notice && (
              <InlineNotice tone="danger">
                {notice}
                {uncertain && (
                  <>
                    <ButtonLink to={`${base}/jobs`}>查看任务</ButtonLink>
                    <Button onClick={() => onUncertainChange(false)}>
                      已核对，解除锁定
                    </Button>
                  </>
                )}
              </InlineNotice>
            )}
          </div>
        </Modal>
      )}
    </>
  )
}
