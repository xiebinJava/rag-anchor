import { useCallback, useEffect, useRef, useState } from 'react'
import { Button, InlineNotice, SurfaceCard } from '@/components/ui'
import { ApiError, apiRequest } from '@/lib/api/client'
import type { components } from '@/lib/api/generated'
import { useResource } from './useResource'
import detail from './KnowledgeBaseDetail.module.css'

type Schemas = components['schemas']

function PilotControls({ knowledgeBaseId }: { knowledgeBaseId: string }) {
  const path = `/admin/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/query-pilot`
  const load = useCallback(
    (signal: AbortSignal) =>
      apiRequest<Schemas['PilotStatus']>({ path, auth: true, signal }),
    [path],
  )
  const resource = useResource(path, load, 0, false)
  const request = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const status = resource.data

  useEffect(() => () => request.current?.abort(), [])

  async function toggle() {
    if (
      !status ||
      request.current ||
      (!status.eligible && !status.configured_enabled)
    )
      return
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setError('')
    try {
      const next = await apiRequest<Schemas['PilotStatus']>({
        path,
        auth: true,
        method: 'PUT',
        data: {
          enabled: !status.configured_enabled,
          expected_epoch: status.epoch,
        } satisfies Schemas['PilotUpdate'],
        signal: controller.signal,
      })
      if (!controller.signal.aborted) resource.updateData(() => next)
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(
          failure instanceof ApiError && failure.status === 409
            ? '试用状态或验收报告已变化，已重新读取。'
            : '暂时无法更新试用状态。',
        )
        resource.reload()
      }
    } finally {
      request.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  if (resource.loading) return <p role="status">正在读取试用状态…</p>
  if (resource.error || !status)
    return (
      <InlineNotice
        tone="danger"
        action={<Button onClick={resource.reload}>重试</Button>}
      >
        暂时无法读取试用状态。
      </InlineNotice>
    )
  return (
    <>
      <p role="status">
        {status.enabled
          ? '已启用'
          : status.eligible
            ? '当前索引已通过试用验收'
            : '当前知识库暂无有效的试用验收报告'}
      </p>
      {(status.eligible || status.configured_enabled) && (
        <div>
          <Button loading={busy} onClick={() => void toggle()}>
            {status.configured_enabled ? '关闭试用' : '开启试用'}
          </Button>
        </div>
      )}
      {error && <InlineNotice tone="danger">{error}</InlineNotice>}
    </>
  )
}

export function QueryPilotPanel({
  knowledgeBaseId,
}: {
  knowledgeBaseId: string
}) {
  const [expanded, setExpanded] = useState(false)
  return (
    <SurfaceCard className={detail.content} aria-label="自动拆分试用设置">
      <div className={detail.sectionHeading}>
        <div>
          <h2>自动拆分试用</h2>
          <p>适用于当前库的控制台单次知识问答。</p>
        </div>
        <Button
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? '收起设置' : '查看试用状态'}
        </Button>
      </div>
      {expanded && <PilotControls knowledgeBaseId={knowledgeBaseId} />}
    </SurfaceCard>
  )
}
