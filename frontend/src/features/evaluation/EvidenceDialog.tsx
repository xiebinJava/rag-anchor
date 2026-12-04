import { useCallback } from 'react'
import { Button, FeedbackState, Modal, StatusBadge } from '@/components/ui'
import { ChunkText } from '@/features/knowledge-bases/ChunkText'
import { formatSourceLocation } from '@/features/knowledge-bases/presentation'
import { useResource } from '@/features/knowledge-bases/useResource'
import { ApiError } from '@/lib/api/client'
import { readRunEvidence } from './runApi'
import styles from './EvaluationPage.module.css'

export function EvidenceDialog({
  runId,
  caseId,
  chunkId,
  restricted,
  onClose,
}: {
  runId: string
  caseId: string
  chunkId: string
  restricted: boolean
  onClose: () => void
}) {
  const key = JSON.stringify([runId, caseId, chunkId])
  const load = useCallback(
    (signal: AbortSignal) => readRunEvidence(runId, caseId, chunkId, signal),
    [runId, caseId, chunkId],
  )
  const result = useResource(key, load, 0, false)
  const item = result.data
  const inaccessible =
    restricted ||
    (result.error instanceof ApiError &&
      [403, 404].includes(result.error.status ?? 0))
  const sourceChanged =
    result.error instanceof ApiError && result.error.reason === 'source_changed'
  return (
    <Modal
      open
      title="分片原文"
      onClose={onClose}
      footer={<Button onClick={onClose}>关闭</Button>}
    >
      {inaccessible ? (
        <FeedbackState kind="error" title="这条证据的原文已不可查看" />
      ) : result.error ? (
        <FeedbackState
          kind="error"
          title={sourceChanged ? '读取时来源已变化' : '原文加载失败'}
          action={<Button onClick={result.reload}>重试</Button>}
        />
      ) : !item ? (
        <FeedbackState kind="loading" title="正在打开原文" />
      ) : (
        <section className={styles.form}>
          <div>
            <h3>{item.title}</h3>
            <p className={styles.source}>
              分片 {item.position + 1}
              {formatSourceLocation(item.source_location) &&
                ' · ' + formatSourceLocation(item.source_location)}
            </p>
            <StatusBadge tone="info">召回第 {item.rank} 名</StatusBadge>
            {item.cited && <StatusBadge tone="success">已引用</StatusBadge>}
          </div>
          <ChunkText label={item.title + '分片原文'} content={item.content} />
        </section>
      )}
    </Modal>
  )
}
