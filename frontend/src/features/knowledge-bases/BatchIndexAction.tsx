import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Button, ButtonLink, InlineNotice, Modal } from '@/components/ui'
import {
  publishDocumentIndexes,
  type DocumentIndexSubmission,
  type DocumentIndexTarget,
} from './api'
import { batchJobSearch, indexRejectionMessage } from './jobStatus'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { errorMessage, isUncertainWrite } from './requestErrors'
import styles from './KnowledgeBaseDetail.module.css'

export type SelectedDocument = DocumentIndexTarget & { title: string }

export function BatchIndexAction({
  targets,
  disabled,
  uncertain,
  onUncertainChange,
  onClear,
}: {
  targets: SelectedDocument[]
  disabled: boolean
  uncertain: boolean
  onUncertainChange: (
    targets: DocumentIndexTarget[],
    uncertain: boolean,
  ) => void
  onClear: () => void
}) {
  const { kb, base, refreshAll } = useKnowledgeBaseDetail()
  const navigate = useNavigate()
  const [open, setOpen] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState<DocumentIndexSubmission[] | null>(null)
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])

  const accepted =
    result?.flatMap((item) => (item.job_id ? [item.job_id] : [])) ?? []
  const failed = result?.filter((item) => item.error) ?? []
  function close() {
    if (request.current) return
    setOpen(false)
    setError('')
    if (result) {
      setResult(null)
      onClear()
      refreshAll()
    }
  }

  async function confirm() {
    if (disabled || uncertain || !targets.length || request.current || result)
      return
    // Use only the version selected and shown to the administrator.
    const input = targets.map(({ document_id, revision_id }) => ({
      document_id,
      revision_id,
    }))
    const controller = new AbortController()
    request.current = controller
    setPending(true)
    setError('')
    onUncertainChange(input, true)
    try {
      const result = await publishDocumentIndexes(
        kb.id,
        input,
        controller.signal,
      )
      if (controller.signal.aborted) return
      onUncertainChange(input, false)
      const ids = result.flatMap((item) => (item.job_id ? [item.job_id] : []))
      if (ids.length === input.length) {
        onClear()
        navigate(base + '/jobs?' + batchJobSearch(ids).toString())
      } else {
        setResult(result)
      }
    } catch (failure) {
      if (controller.signal.aborted) return
      const unknown = isUncertainWrite(failure)
      onUncertainChange(input, unknown)
      setError(unknown ? '' : errorMessage(failure))
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  return (
    <>
      <Button
        variant="primary"
        disabled={disabled || !targets.length}
        onClick={() => setOpen(true)}
      >
        批量启动解析
      </Button>
      {open && (
        <Modal
          open
          title="批量启动解析"
          dismissible={!pending}
          onClose={close}
          footer={
            <>
              <Button disabled={pending} onClick={close}>
                {result ? '关闭' : '取消'}
              </Button>
              {result ? (
                accepted.length > 0 && (
                  <ButtonLink
                    variant="primary"
                    to={base + '/jobs?' + batchJobSearch(accepted).toString()}
                  >
                    查看任务（{accepted.length}）
                  </ButtonLink>
                )
              ) : (
                <Button
                  variant="primary"
                  loading={pending}
                  disabled={disabled || uncertain || !targets.length}
                  onClick={() => void confirm()}
                >
                  确认启动
                </Button>
              )}
            </>
          }
        >
          <div className={styles.content}>
            {result ? (
              <>
                <p>
                  已受理 {accepted.length} 篇，{failed.length} 篇无法提交。
                </p>
                {failed.map((item) => (
                  <p className={styles.breakWord} key={item.document_id}>
                    {
                      targets.find(
                        (target) => target.document_id === item.document_id,
                      )?.title
                    }
                    {' · '}
                    {item.error && indexRejectionMessage[item.error]}
                  </p>
                ))}
              </>
            ) : (
              <p>
                为已选的 {targets.length}{' '}
                篇文档生成向量并发布。其他已发布文档沿用现有向量。
              </p>
            )}
            {uncertain && !pending && (
              <InlineNotice tone="danger">
                提交结果尚未确认，请先到任务页核对。
                <ButtonLink to={base + '/jobs'}>查看任务</ButtonLink>
                <Button onClick={() => onUncertainChange(targets, false)}>
                  已核对，解除锁定
                </Button>
              </InlineNotice>
            )}
            {error && <InlineNotice tone="danger">{error}</InlineNotice>}
          </div>
        </Modal>
      )}
    </>
  )
}
