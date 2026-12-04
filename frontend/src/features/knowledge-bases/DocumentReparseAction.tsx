import { useEffect, useRef, useState } from 'react'
import { Button, InlineNotice, Modal } from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import {
  reparseDocument,
  type ReparseDocumentInput,
  type ReparsedDocument,
} from './api'
import { errorMessage, isUncertainWrite } from './requestErrors'
import styles from './KnowledgeBaseDetail.module.css'

const reparseConflicts: Record<string, string> = {
  'active document revision changed': '活跃版本已变更，请刷新后重新确认。',
  'knowledge base chunk config changed':
    '知识库默认配置已变更，请刷新后重新确认。',
  'active document already uses the default chunk config':
    '活跃版本已使用知识库默认配置。',
  'document has different source content awaiting publication':
    '另有原文版本待发布，请先检查该版本。',
  'matching document revision is unavailable':
    '相同配置的历史版本不可用，请检查文档版本。',
  'document reparse unavailable: source_unavailable':
    '原文无法核对，请重新上传原文件。',
  'document reparse unavailable: source_too_large':
    '原文超过当前处理大小限制。',
  'document reparse unavailable: no_active_revision':
    '此文档的活跃版本已变更，请刷新页面。',
  'document reparse unavailable: knowledge_base_inactive': '知识库已停用。',
  'document reparse unavailable: unsupported_format':
    '该文档的来源格式暂不支持重新解析。',
  'document source cannot be reparsed': '无法从原文生成可用分片。',
}

export function DocumentReparseAction({
  documentId,
  revisionId,
  configHash,
  disabled,
  replacesPending,
  onStaged,
  onRefresh,
}: {
  documentId: string
  revisionId: string
  configHash: string | undefined
  disabled: boolean
  replacesPending: boolean
  onStaged: (candidate: ReparsedDocument) => void
  onRefresh: () => void
}) {
  const [request, setRequest] = useState<ReparseDocumentInput | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [needsRefresh, setNeedsRefresh] = useState(false)
  const inFlight = useRef<AbortController | null>(null)
  useEffect(() => () => inFlight.current?.abort(), [])

  function open() {
    if (disabled || !configHash) return
    setError('')
    setNeedsRefresh(false)
    setRequest({
      expected_active_revision_id: revisionId,
      expected_chunk_config_hash: configHash,
    })
  }

  function close() {
    if (inFlight.current) return
    setRequest(null)
    if (needsRefresh) onRefresh()
  }

  async function confirm() {
    if (!request || disabled || needsRefresh || inFlight.current) return
    const controller = new AbortController()
    inFlight.current = controller
    setPending(true)
    setError('')
    try {
      const result = await reparseDocument(
        documentId,
        request,
        controller.signal,
      )
      if (controller.signal.aborted) return
      if (
        result.document_id !== documentId ||
        result.revision_id === revisionId ||
        !result.revision_id ||
        !result.reparse_id ||
        result.status !== 'ready' ||
        result.chunk_count < 1
      )
        throw new Error('Invalid reparse response')
      setRequest(null)
      onStaged(result)
    } catch (failure) {
      if (controller.signal.aborted) return
      const uncertain = isUncertainWrite(failure)
      setNeedsRefresh(
        uncertain ||
          (failure instanceof ApiError &&
            [404, 409].includes(failure.status ?? 0)),
      )
      if (uncertain) {
        setError('尚未确认是否生成新版本，请关闭弹窗并刷新文档。')
      } else if (failure instanceof ApiError && failure.status === 404) {
        setError('文档已不可用，请刷新页面。')
      } else {
        const message =
          failure instanceof ApiError &&
          Object.hasOwn(reparseConflicts, failure.message)
            ? reparseConflicts[failure.message]
            : errorMessage(failure)
        setError(message)
      }
    } finally {
      inFlight.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  return (
    <>
      <Button disabled={disabled || !configHash} onClick={open}>
        按当前配置重新解析
      </Button>
      {request && (
        <Modal
          open
          title="重新解析文档"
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
                  loading={pending}
                  disabled={disabled}
                  onClick={() => void confirm()}
                >
                  确认重新解析
                </Button>
              )}
            </>
          }
        >
          <div className={styles.content}>
            <p>使用对照表中的知识库默认配置，为这篇文档生成待发布版本。</p>
            <p className={styles.muted}>
              可以先检查新分片。索引发布成功后，召回和问答会使用新版本。
            </p>
            {replacesPending && (
              <p className={styles.muted}>
                本次结果将接替同一原文的待发布版本，旧版本仍可在版本记录中查看。
              </p>
            )}
            {error && <InlineNotice tone="danger">{error}</InlineNotice>}
          </div>
        </Modal>
      )}
    </>
  )
}
