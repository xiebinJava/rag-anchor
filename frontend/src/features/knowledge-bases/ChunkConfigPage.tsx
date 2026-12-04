import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import {
  Button,
  FeedbackState,
  InlineNotice,
  Input,
  SurfaceCard,
} from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import { getChunkConfig, saveChunkConfig, type ChunkConfig } from './api'
import {
  ChunkConfigFields,
  chunkConfigChanged,
  chunkConfigValues,
  focusChunkConfigError,
  isEditableChunkConfig,
  validateChunkConfig,
} from './ChunkConfigFields'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { formatDate } from './presentation'
import {
  errorMessage,
  isUncertainWrite,
  validationFieldErrors,
} from './requestErrors'
import { useResource } from './useResource'
import styles from './KnowledgeBaseDetail.module.css'

export function ChunkConfigPage() {
  const { kb, refreshVersion } = useKnowledgeBaseDetail()
  const [notice, setNotice] = useState('')
  const load = useCallback(
    (signal: AbortSignal) => getChunkConfig(kb.id, signal),
    [kb.id],
  )
  const resource = useResource(`config:${kb.id}`, load, refreshVersion)
  return (
    <section className={styles.content}>
      <div className={styles.sectionHeading}>
        <div>
          <h2>分片配置</h2>
          <p>控制新文档版本的切分大小，单位为 tokens。</p>
        </div>
      </div>
      <InlineNotice>
        保存后用于后续上传和新解析的文档版本；已有版本保持原配置。普通索引重建不会自动重新解析旧文档。
      </InlineNotice>
      {notice && <InlineNotice>{notice}</InlineNotice>}
      {!resource.data ? (
        <FeedbackState
          kind={resource.error ? 'error' : 'loading'}
          title={resource.error ? '配置加载失败' : '正在加载配置…'}
          action={
            resource.error ? (
              <Button onClick={resource.reload}>重试</Button>
            ) : undefined
          }
        />
      ) : (
        <ConfigForm
          key={resource.data.chunk_config_hash}
          config={resource.data}
          unavailable={resource.loading || Boolean(resource.error)}
          onSaved={() => {
            setNotice('分片默认配置已保存，已有文档版本未改变。')
            resource.reload()
          }}
          onVerified={() => {
            setNotice('已重新读取服务端配置，请核对后再修改。')
            resource.reload()
          }}
        />
      )}
      {resource.error && resource.data && (
        <InlineNotice tone="danger">
          刷新配置失败，请先刷新确认最新配置再修改。
        </InlineNotice>
      )}
    </section>
  )
}
function ConfigForm({
  config,
  onSaved,
  onVerified,
  unavailable,
}: {
  config: ChunkConfig
  onSaved: () => void
  onVerified: () => void
  unavailable: boolean
}) {
  const { kb, canWrite, refreshAll } = useKnowledgeBaseDetail()
  const [values, setValues] = useState(() =>
    chunkConfigValues(config.chunk_config),
  )
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const [verifying, setVerifying] = useState(false)
  const [uncertain, setUncertain] = useState(false)
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  const strategy =
    typeof config.chunk_config.strategy === 'string'
      ? config.chunk_config.strategy
      : '未知'
  const counter =
    typeof config.chunk_config.token_counter === 'string'
      ? config.chunk_config.token_counter
      : '未知'
  const unsupported = !isEditableChunkConfig(config.chunk_config)
  const dirty = chunkConfigChanged(
    values,
    chunkConfigValues(config.chunk_config),
  )
  const disabled =
    pending || verifying || uncertain || !canWrite || unsupported || unavailable

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (request.current || disabled) return
    const { data, errors } = validateChunkConfig(values)
    setFieldErrors(errors)
    setError('')
    if (Object.keys(errors).length) {
      focusChunkConfigError(event.currentTarget, errors)
      return
    }
    const controller = new AbortController()
    request.current = controller
    setPending(true)
    try {
      await saveChunkConfig(kb.id, data, controller.signal)
      if (!controller.signal.aborted) onSaved()
    } catch (failure) {
      if (!controller.signal.aborted) {
        setFieldErrors(validationFieldErrors(failure))
        setUncertain(isUncertainWrite(failure))
        setError(errorMessage(failure))
        if (failure instanceof ApiError && failure.status === 409) refreshAll()
      }
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  async function verifyCurrent() {
    if (request.current) return
    const controller = new AbortController()
    request.current = controller
    setVerifying(true)
    try {
      const current = await getChunkConfig(kb.id, controller.signal)
      if (!controller.signal.aborted) {
        setValues(chunkConfigValues(current.chunk_config))
        setFieldErrors({})
        setError('')
        setUncertain(false)
        onVerified()
      }
    } catch (failure) {
      if (!controller.signal.aborted) setError(errorMessage(failure))
    } finally {
      request.current = null
      if (!controller.signal.aborted) setVerifying(false)
    }
  }

  return (
    <SurfaceCard>
      <form
        onSubmit={(event) => void submit(event)}
        className={styles.content}
        noValidate
      >
        {error && <InlineNotice tone="danger">{error}</InlineNotice>}
        {uncertain && (
          <InlineNotice tone="danger">
            保存结果尚未确认，已暂停再次提交。重新读取会将表单替换为服务端当前配置。
            <Button loading={verifying} onClick={() => void verifyCurrent()}>
              重新读取配置
            </Button>
          </InlineNotice>
        )}
        {unsupported && (
          <InlineNotice tone="danger">
            当前分片策略或计数规则暂不支持在此编辑。
          </InlineNotice>
        )}
        <ChunkConfigFields
          values={values}
          errors={fieldErrors}
          disabled={disabled}
          onChange={(key, value) => {
            setValues((previous) => ({ ...previous, [key]: value }))
            setFieldErrors({})
            setError('')
          }}
        />
        <div className={styles.configGrid}>
          <Input
            label="切分策略"
            value={
              strategy === 'structure' ? 'structure · 按文档结构' : strategy
            }
            readOnly
          />
          <Input
            label="Token 计数规则"
            value={counter}
            readOnly
            hint="该计数用于当前切分流程，不等同于所有模型的计费分词。"
          />
        </div>
        <div className={styles.formFooter}>
          <span className={styles.muted}>
            更新于 {formatDate(config.updated_at)}
          </span>
          <Button
            variant="primary"
            type="submit"
            loading={pending}
            disabled={!dirty || disabled}
          >
            保存分片配置
          </Button>
        </div>
      </form>
    </SurfaceCard>
  )
}
