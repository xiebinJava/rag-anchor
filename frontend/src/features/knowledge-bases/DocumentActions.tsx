import { useEffect, useRef, useState } from 'react'
import { DocumentIndexAction } from './DocumentIndexAction'
import { Button, InlineNotice, Modal } from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import {
  deactivateDocument,
  softDeleteDocument,
  type DocumentItem,
} from './api'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { errorMessage, isUncertainWrite } from './requestErrors'
import styles from './KnowledgeBaseDetail.module.css'

const actions = {
  deactivate: {
    label: '停用',
    submit: deactivateDocument,
    effect: '文档仍保留在列表中，可以查看历史版本。',
  },
  delete: {
    label: '软删除',
    submit: softDeleteDocument,
    effect: '文档会从默认列表移除。勾选“包含已软删除”可查看历史版本。',
  },
}

type Action = keyof typeof actions

export function DocumentActions({
  document,
  disabled,
  indexAction,
  onResult,
}: {
  document: DocumentItem
  disabled: boolean
  indexAction?: {
    revisionId: string | null
    uncertain: boolean
    onUncertainChange: (uncertain: boolean) => void
  }
  onResult: (updated: DocumentItem, message: string) => void
}) {
  const { invalidateDocumentResults, refreshAll } = useKnowledgeBaseDetail()
  const [action, setAction] = useState<Action | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [needsRefresh, setNeedsRefresh] = useState(false)
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])

  const selected = action ? actions[action] : null
  const deleted = document.retirement_status === 'soft_deleted'
  const canDeactivate = document.retirement_status !== 'inactive' && !deleted

  function open(next: Action) {
    setError('')
    setNeedsRefresh(false)
    setAction(next)
  }

  function close() {
    if (request.current) return
    setAction(null)
    if (needsRefresh) refreshAll()
  }

  async function confirm() {
    if (!selected || request.current || disabled || needsRefresh || deleted)
      return
    if (action === 'deactivate' && !canDeactivate) return
    const controller = new AbortController()
    request.current = controller
    invalidateDocumentResults()
    setPending(true)
    setError('')
    try {
      const updated = await selected.submit(document.id, controller.signal)
      if (controller.signal.aborted) return
      const state = updated.retirement_status
      if (
        updated.id !== document.id ||
        updated.knowledge_base_id !== document.knowledge_base_id ||
        updated.active_revision_id !== null ||
        (state !== 'soft_deleted' &&
          (action === 'delete' || state !== 'inactive'))
      )
        throw new Error('Invalid document retirement response')
      setAction(null)
      onResult(
        updated,
        `“${updated.title}”${state === 'soft_deleted' ? '已软删除' : '已停用'}。`,
      )
      refreshAll()
    } catch (failure) {
      if (controller.signal.aborted) return
      const unknown = isUncertainWrite(failure)
      const missing = failure instanceof ApiError && failure.status === 404
      setNeedsRefresh(unknown || missing)
      setError(
        unknown
          ? '尚未确认操作结果。请关闭弹窗并刷新文档状态。'
          : missing
            ? '该文档已不存在，请关闭弹窗并刷新。'
            : failure instanceof ApiError &&
                failure.message === 'document has no revisions'
              ? '该文档暂无可操作的版本。'
              : errorMessage(failure),
      )
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  return (
    <>
      {!deleted && (
        <div
          className={styles.documentActions}
          role="group"
          aria-label={`${document.title}的操作`}
        >
          {indexAction && (
            <DocumentIndexAction
              key={indexAction.revisionId}
              document={document}
              disabled={disabled || !canDeactivate}
              {...indexAction}
            />
          )}
          {canDeactivate && (
            <Button
              variant="ghost"
              disabled={disabled}
              onClick={() => open('deactivate')}
            >
              停用
            </Button>
          )}
          <Button
            variant="ghost"
            disabled={disabled}
            onClick={() => open('delete')}
          >
            软删除
          </Button>
        </div>
      )}
      {selected && (
        <Modal
          open
          title={`${selected.label}文档`}
          dismissible={!pending}
          onClose={close}
          footer={
            <>
              <Button disabled={pending} onClick={close}>
                {needsRefresh ? '关闭并刷新' : '取消'}
              </Button>
              {!needsRefresh && (
                <Button
                  variant={action === 'delete' ? 'danger' : 'primary'}
                  loading={pending}
                  disabled={
                    disabled ||
                    deleted ||
                    (action === 'deactivate' && !canDeactivate)
                  }
                  onClick={() => void confirm()}
                >
                  确认{selected.label}
                </Button>
              )}
            </>
          }
        >
          <div className={styles.content}>
            <p className={styles.breakWord}>
              “{document.title}”将从召回和问答引用中移除。
            </p>
            <p className={styles.muted}>{selected.effect}</p>
            {error && <InlineNotice tone="danger">{error}</InlineNotice>}
          </div>
        </Modal>
      )}
    </>
  )
}
