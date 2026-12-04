import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type FormEvent,
} from 'react'
import { useParams, useSearchParams } from 'react-router-dom'
import { CheckCircle2, FileText, Link2, Upload } from 'lucide-react'
import {
  Button,
  ButtonLink,
  FeedbackState,
  InlineNotice,
  Input,
  Pagination,
  SegmentedControl,
  SurfaceCard,
} from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import {
  commitPreview,
  createFileImport,
  createLinkImport,
  createReplacementImport,
  findReplacementImport,
  createPreview,
  deletePreview,
  getDocument,
  getImportCapabilities,
  updatePreviewConfig,
  type DocumentItem,
  type Preview,
  type UploadedDocument,
} from './api'
import { BatchUploadPanel } from './BatchUploadPanel'
import { formatFileLimit, textFormats, uploadExtension } from './uploadFiles'
import { AsyncImportPanel, importErrorMessage } from './AsyncImportPanel'
import {
  ChunkConfigFields,
  chunkConfigChanged,
  chunkConfigValues,
  focusChunkConfigError,
  isEditableChunkConfig,
  validateChunkConfig,
  type ChunkConfigValues,
} from './ChunkConfigFields'
import { useResource } from './useResource'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { formatDate } from './presentation'
import {
  errorMessage,
  isUncertainWrite,
  previewFailure,
  previewFailureMessage,
  validationFieldErrors,
} from './requestErrors'
import styles from './KnowledgeBaseDetail.module.css'

type UploadMode = 'file' | 'link'
type UploadRequest = { key: string; replacement?: DocumentItem }

function previewWarning(warning: string) {
  if (/^chunk \d+ was split because it exceeded max_tokens$/.test(warning))
    return '部分段落超过最大大小，已拆成多个分片。'
  if (warning === 'preview produced no chunks') return '预览未生成分片。'
  return warning
}

export function UploadPage() {
  const { kb } = useKnowledgeBaseDetail()
  const [params] = useSearchParams()
  return params.get('mode') === 'batch' && !params.get('import') ? (
    <BatchUploadPanel key={kb.id} />
  ) : (
    <UploadForm key={kb.id} />
  )
}

export function DocumentReplacementPage() {
  const { documentId = '' } = useParams()
  const { kb, base, refreshVersion } = useKnowledgeBaseDetail()
  const load = useCallback(
    (signal: AbortSignal) => getDocument(documentId, signal),
    [documentId],
  )
  const resource = useResource(
    'replacement:' + documentId,
    load,
    refreshVersion,
  )
  const document = resource.data?.document
  const belongs =
    document?.id === documentId && document.knowledge_base_id === kb.id
  const docPath = base + '/documents/' + encodeURIComponent(documentId)
  const eligible =
    belongs &&
    document.source_type === 'upload' &&
    !document.retirement_status &&
    document.active_revision_status === 'active'
  if (!document || !belongs)
    return (
      <FeedbackState
        kind={resource.loading ? 'loading' : 'error'}
        title={resource.loading ? '正在读取文档…' : '无法读取当前知识库的文档'}
        action={
          <div className={styles.actions}>
            <ButtonLink to={base + '/documents'}>返回文档列表</ButtonLink>
            {resource.error && (
              <Button onClick={resource.reload}>重试读取文档状态</Button>
            )}
          </div>
        }
      />
    )
  return (
    <section className={styles.content}>
      <div className={styles.actions}>
        <ButtonLink to={docPath}>返回文档</ButtonLink>
      </div>
      {resource.error && (
        <InlineNotice
          tone="danger"
          action={<Button onClick={resource.reload}>重试</Button>}
        >
          刷新文档失败，上传新版暂不可用。
        </InlineNotice>
      )}
      <UploadForm
        key={document.id}
        replacement={document}
        replacementEligible={eligible}
        replacementWritable={
          eligible && resource.current && !resource.loading && !resource.error
        }
      />
    </section>
  )
}

function UploadForm({
  replacement,
  replacementEligible = true,
  replacementWritable = true,
}: {
  replacement?: DocumentItem
  replacementEligible?: boolean
  replacementWritable?: boolean
}) {
  const {
    kb,
    base,
    refreshAll,
    canWrite: libraryWritable,
    refreshVersion,
  } = useKnowledgeBaseDetail()
  const canWrite = libraryWritable && replacementWritable
  const [params, setParams] = useSearchParams()
  const importId = params.get('import')
  const loadCapabilities = useCallback(
    (signal: AbortSignal) => getImportCapabilities(kb.id, signal),
    [kb.id],
  )
  const importFormats = useResource(
    `import-formats:${kb.id}`,
    loadCapabilities,
    refreshVersion,
  )
  const capabilities = importFormats.data
  const formats = [...textFormats, ...(capabilities?.file_formats ?? [])]
  const maxFileBytes =
    importFormats.current && !importFormats.loading && !importFormats.error
      ? capabilities?.max_file_bytes
      : undefined
  const fileLimitHint =
    maxFileBytes === undefined
      ? ''
      : `单个文件最大 ${formatFileLimit(maxFileBytes)}。`
  const linkBinding = replacement ? undefined : capabilities?.link_bindings?.[0]
  const [mode, setMode] = useState<UploadMode>('file')
  const [link, setLink] = useState('')
  const linkMode = mode === 'link' && Boolean(linkBinding)
  const uploadRequest = useRef<UploadRequest | null>(null)
  const fileForm = useRef<HTMLFormElement | null>(null)
  const [recoveryAvailable, setRecoveryAvailable] = useState(false)
  const titleId = useId()
  const configHeadingId = useId()
  const [file, setFile] = useState<File | null>(null)
  const [preview, setPreview] = useState<Preview | null>(null)
  const [draftConfig, setDraftConfig] = useState<ChunkConfigValues | null>(null)
  const [configErrors, setConfigErrors] = useState<Record<string, string>>({})
  const [result, setResult] = useState<UploadedDocument | null>(null)
  const [title, setTitle] = useState('')
  const [error, setError] = useState('')
  const [info, setInfo] = useState('')
  const [pending, setPending] = useState<
    'preview' | 'update' | 'commit' | 'discard' | 'recover' | null
  >(null)
  const [expired, setExpired] = useState(false)
  const [uncertain, setUncertain] = useState(false)
  const [previewBlocked, setPreviewBlocked] = useState(false)
  const [lookupRequired, setLookupRequired] = useState(false)
  const [fileError, setFileError] = useState('')
  const [linkError, setLinkError] = useState('')
  const [titleError, setTitleError] = useState('')
  const [offset, setOffset] = useState(0)
  const request = useRef<AbortController | null>(null)
  const uncommittedPreview = useRef<string | null>(null)
  const appliedConfig = preview && chunkConfigValues(preview.chunk_config)
  const configValues = draftConfig ?? appliedConfig
  const configDirty = Boolean(
    appliedConfig &&
      configValues &&
      chunkConfigChanged(configValues, appliedConfig),
  )
  const editableConfig =
    preview !== null && isEditableChunkConfig(preview.chunk_config)
  const previewUnavailable = !canWrite || expired || uncertain || previewBlocked
  const previewControlsDisabled = previewUnavailable || Boolean(pending)
  useEffect(
    () => () => {
      request.current?.abort()
      if (uncommittedPreview.current)
        void deletePreview(uncommittedPreview.current).catch(() => undefined)
    },
    [],
  )
  useEffect(() => {
    if (!preview || result) return
    const remaining = new Date(preview.expires_at).valueOf() - Date.now()
    setExpired(remaining <= 0)
    if (remaining <= 0) return
    const timer = window.setTimeout(
      () => setExpired(true),
      Math.min(remaining, 2_147_483_647),
    )
    return () => window.clearTimeout(timer)
  }, [preview, result])
  function openImport(id: string) {
    const next = new URLSearchParams(params)
    next.set('import', id)
    setRecoveryAvailable(false)
    setParams(next, { replace: true })
  }

  async function recoverReplacement() {
    const attempt = uploadRequest.current
    if (!attempt?.replacement || request.current || pending) return
    const controller = new AbortController()
    request.current = controller
    setPending('recover')
    setError('')
    try {
      const accepted = await findReplacementImport(
        attempt.replacement,
        attempt.key,
        controller.signal,
      )
      if (!controller.signal.aborted) openImport(accepted.import_id)
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(
          failure instanceof ApiError && failure.status === 404
            ? '暂未查到已受理的上传记录。请稍后再核对。'
            : importErrorMessage(failure),
        )
      }
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(null)
    }
  }

  async function inspect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (request.current || pending || !canWrite) return
    const form = event.currentTarget
    setFileError('')
    setLinkError('')
    setError('')
    const linkValue = link.trim()
    let asynchronous = linkMode
    if (linkMode) {
      if (!linkValue) {
        setLinkError('请输入云文档链接。')
        return
      }
    } else {
      if (!file) {
        setFileError('请选择文件。')
        return
      }
      const extension = uploadExtension(file)
      if (!extension || !formats.includes(extension) || file.size === 0) {
        setFileError('请选择支持的非空文件。')
        return
      }
      asynchronous = Boolean(replacement) || !textFormats.includes(extension)
      if (maxFileBytes !== undefined && file.size > maxFileBytes) {
        setFileError(`文件超过大小限制。${fileLimitHint}`)
        return
      }
    }
    const controller = new AbortController()
    request.current = controller
    setPending('preview')
    setError('')
    setInfo('')
    try {
      if ((linkMode && linkBinding) || (asynchronous && file)) {
        const attempt = uploadRequest.current ?? {
          key: crypto.randomUUID(),
          replacement,
        }
        uploadRequest.current = attempt
        const { key, replacement: target } = attempt
        const accepted =
          target && file
            ? await createReplacementImport(
                target,
                key,
                file,
                controller.signal,
              )
            : linkMode && linkBinding
              ? await createLinkImport(
                  {
                    knowledge_base_id: kb.id,
                    binding_id: linkBinding.binding_id,
                    request_key: key,
                    url: linkValue,
                  },
                  controller.signal,
                )
              : file &&
                (await createFileImport(kb.id, key, file, controller.signal))
        if (accepted && !controller.signal.aborted)
          openImport(accepted.import_id)
        return
      }
      if (!file) return
      const value = await createPreview(kb.id, file, controller.signal)
      if (controller.signal.aborted) return
      uncommittedPreview.current = value.preview_id
      setPreview(value)
      setDraftConfig(null)
      setConfigErrors({})
      setTitle(value.title)
      setOffset(0)
      setUncertain(false)
      setPreviewBlocked(false)
      setLookupRequired(false)
      setTitleError('')
    } catch (error) {
      if (!controller.signal.aborted) {
        if (replacement && isUncertainWrite(error)) setRecoveryAvailable(true)
        if (error instanceof ApiError && error.status === 413 && !linkMode) {
          setFileError(`文件超过服务器上传限制。${fileLimitHint}`)
          importFormats.reload()
        } else if (error instanceof ApiError && error.validationIssues.length) {
          if (linkMode) setLinkError('请输入此知识库支持的云文档链接。')
          else setFileError(errorMessage(error))
        } else
          setError(
            asynchronous ? importErrorMessage(error) : errorMessage(error),
          )
        if (error instanceof ApiError && error.status === 409) {
          if (
            replacement &&
            (error.reason === 'replacement_changed' ||
              error.reason === 'request_key_conflict')
          ) {
            uploadRequest.current = null
            setRecoveryAvailable(false)
            setFile(null)
            form.reset()
          }
          refreshAll()
        }
      }
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(null)
    }
  }
  async function regeneratePreview(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (
      !preview ||
      !configValues ||
      !configDirty ||
      !editableConfig ||
      previewControlsDisabled ||
      request.current
    )
      return
    if (Date.now() >= new Date(preview.expires_at).valueOf()) {
      setExpired(true)
      return
    }

    const { data, errors } = validateChunkConfig(configValues)
    setConfigErrors(errors)
    setError('')
    setInfo('')
    if (Object.keys(errors).length) {
      focusChunkConfigError(event.currentTarget, errors)
      return
    }

    const controller = new AbortController()
    request.current = controller
    setPending('update')
    try {
      const updated = await updatePreviewConfig(
        preview.preview_id,
        data,
        controller.signal,
      )
      if (controller.signal.aborted) return
      if (
        updated.preview_id !== preview.preview_id ||
        updated.knowledge_base_id !== kb.id ||
        updated.content_hash !== preview.content_hash
      )
        throw new Error('Unexpected preview identity')
      setPreview(updated)
      setDraftConfig(null)
      setOffset(0)
      setInfo('分片预览已更新。')
    } catch (failure) {
      if (controller.signal.aborted) return
      const conflict = previewFailure(failure)
      const unknown = isUncertainWrite(failure)
      const fields = validationFieldErrors(failure)
      setConfigErrors(fields)
      if (conflict === 'expired') {
        setExpired(true)
      } else {
        if (unknown || conflict) setPreviewBlocked(true)
        setLookupRequired(conflict === 'consumed')
        if (unknown)
          setError('分片预览更新结果尚未确认，请重新选择文件生成新预览。')
        else
          setError(
            previewFailureMessage(conflict) ||
              (Object.keys(fields).length ? '' : errorMessage(failure)),
          )
      }
      if (conflict === 'library_inactive' || conflict === 'library_missing')
        refreshAll()
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(null)
    }
  }

  async function discard() {
    if (request.current || pending) return
    const id = uncommittedPreview.current
    uncommittedPreview.current = null
    setPending('discard')
    setError('')
    setInfo('')
    try {
      if (id) await deletePreview(id)
    } catch {
      setInfo('旧预览未能立即清理，将由服务端过期回收。')
    } finally {
      setPreview(null)
      setDraftConfig(null)
      setConfigErrors({})
      setFile(null)
      setTitle('')
      setExpired(false)
      setUncertain(false)
      setPreviewBlocked(false)
      setLookupRequired(false)
      setTitleError('')
      setFileError('')
      setPending(null)
      setOffset(0)
    }
  }
  async function commit() {
    if (!preview || configDirty || previewControlsDisabled || request.current)
      return
    if (Date.now() >= new Date(preview.expires_at).valueOf()) {
      setExpired(true)
      return
    }
    if (!title.trim()) {
      setTitleError('请输入文档标题。')
      document.getElementById(titleId)?.focus()
      return
    }
    setTitleError('')
    const controller = new AbortController()
    request.current = controller
    setPending('commit')
    setError('')
    try {
      const value = await commitPreview(
        preview,
        title.trim(),
        controller.signal,
      )
      if (controller.signal.aborted) return
      uncommittedPreview.current = null
      setResult(value)
      refreshAll()
    } catch (error) {
      if (controller.signal.aborted) return
      const conflict = previewFailure(error)
      if (conflict === 'expired') setExpired(true)
      else if (conflict) setPreviewBlocked(true)
      if (conflict === 'library_inactive' || conflict === 'library_missing')
        refreshAll()
      const unknown = isUncertainWrite(error)
      setUncertain(unknown)
      setLookupRequired(conflict === 'consumed')
      setTitleError(validationFieldErrors(error).title || '')
      setError(
        conflict === 'expired'
          ? ''
          : (previewFailureMessage(conflict) || errorMessage(error)) +
              (unknown
                ? ' 入库结果尚未确认，请先查看文档列表，避免重复上传。'
                : ''),
      )
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(null)
    }
  }
  if (importId)
    return (
      <AsyncImportPanel
        key={importId}
        importId={importId}
        replacementDocumentId={replacement?.id}
        writeAllowed={canWrite}
        startOver={(inputType, validationMessage) => {
          const next = new URLSearchParams(params)
          next.delete('import')
          setMode(inputType)
          setFile(null)
          setFileError(validationMessage ?? '')
          setLinkError('')
          setError('')
          uploadRequest.current = null
          setRecoveryAvailable(false)
          setParams(next, { replace: true })
        }}
      />
    )
  const recoveryNotice = recoveryAvailable && (
    <InlineNotice
      action={
        <div className={styles.actions}>
          <Button
            loading={pending === 'recover'}
            disabled={Boolean(pending)}
            onClick={() => void recoverReplacement()}
          >
            核对上传结果
          </Button>
          {canWrite && (
            <Button
              disabled={Boolean(pending)}
              onClick={() => {
                uploadRequest.current = null
                setRecoveryAvailable(false)
                setFile(null)
                setError('')
                fileForm.current?.reset()
              }}
            >
              放弃本次核对
            </Button>
          )}
        </div>
      }
    >
      上传结果待核对。可查看受理结果或重试原上传。换文件前请先放弃本次核对。
    </InlineNotice>
  )
  if (!replacementEligible)
    return (
      <>
        <FeedbackState kind="error" title="仅已发布的本地文档可上传新版" />
        {error && <InlineNotice tone="danger">{error}</InlineNotice>}
        {recoveryNotice}
      </>
    )
  if (result)
    return (
      <SurfaceCard className={styles.success}>
        <CheckCircle2 size={28} aria-hidden="true" />
        <h2>文档已入库，待启动解析</h2>
        <p>
          “{result.title}”已生成 {result.chunk_count}{' '}
          个分片。到文档列表为这篇文档点击「启动解析」，发布成功后即可检索。
        </p>
        <div className={styles.actions}>
          <ButtonLink
            to={`${base}/documents/${encodeURIComponent(result.document_id)}`}
          >
            查看文档
          </ButtonLink>
          <ButtonLink variant="primary" to={`${base}/documents`}>
            前往文档列表
          </ButtonLink>
        </div>
      </SurfaceCard>
    )
  return (
    <section className={styles.content}>
      <div className={styles.sectionHeading}>
        <div>
          <h2>{replacement ? '上传新版' : '上传文档'}</h2>
          <p>
            {replacement
              ? `为“${replacement.title}”上传新版。发布成功前，当前版本继续用于问答。`
              : '确认分片预览后入库，再从文档列表启动解析。'}
          </p>
        </div>
        {!replacement && !preview && !pending && (
          <ButtonLink to={base + '/upload?mode=batch'}>批量上传</ButtonLink>
        )}
      </div>
      <ol className={styles.steps} aria-label="上传步骤">
        <li aria-current={!preview ? 'step' : undefined}>
          {linkMode ? '1. 填写链接' : '1. 选择文件'}
        </li>
        <li aria-current={preview ? 'step' : undefined}>2. 检查分片</li>
        <li>3. 确认入库</li>
      </ol>
      {error && <InlineNotice tone="danger">{error}</InlineNotice>}
      {info && <InlineNotice>{info}</InlineNotice>}
      {recoveryNotice}
      {replacement?.ready_revision_id && (
        <InlineNotice>确认入库后，本次上传会接替当前待解析版本。</InlineNotice>
      )}
      {!preview ? (
        <SurfaceCard>
          <form
            ref={fileForm}
            className={styles.content}
            onSubmit={(event) => void inspect(event)}
          >
            {linkBinding && (
              <SegmentedControl<UploadMode>
                label="导入方式"
                options={[
                  {
                    label: '上传文件',
                    value: 'file',
                    disabled: Boolean(pending),
                  },
                  {
                    label: '云文档链接',
                    value: 'link',
                    disabled: Boolean(pending),
                  },
                ]}
                value={linkMode ? 'link' : 'file'}
                onChange={(value) => {
                  if (request.current || value === mode) return
                  setMode(value)
                  setFile(null)
                  setFileError('')
                  setLinkError('')
                  setError('')
                  uploadRequest.current = null
                }}
              />
            )}
            {linkMode && linkBinding ? (
              <Input
                label="云文档链接"
                name="url"
                type="url"
                placeholder="https://"
                value={link}
                maxLength={2048}
                error={linkError}
                hint={`支持已授权的${linkBinding.link_types.map((kind) => (kind === 'docx' ? '文档直链' : 'Wiki 节点链接')).join('、')}。`}
                disabled={Boolean(pending) || !canWrite}
                onChange={(event) => {
                  setLink(event.target.value)
                  setLinkError('')
                  setError('')
                  uploadRequest.current = null
                }}
              />
            ) : (
              <Input
                type="file"
                name="file"
                label="选择文档"
                error={fileError}
                accept={formats.map((format) => '.' + format).join(',')}
                disabled={Boolean(pending) || !canWrite || recoveryAvailable}
                hint={`${fileLimitHint}支持 ${formats.map((format) => '.' + format).join('、')} 文件。${
                  capabilities?.pdf_ocr_enabled ? '扫描页将自动识别文字。' : ''
                }`}
                onChange={(event) => {
                  setFile(event.target.files?.[0] || null)
                  uploadRequest.current = null
                  setRecoveryAvailable(false)
                  setFileError('')
                  setError('')
                }}
              />
            )}
            <div className={styles.formFooter}>
              <span className={styles.muted}>
                使用当前知识库的默认分片配置。
              </span>
              <Button
                variant="primary"
                type="submit"
                loading={pending === 'preview'}
                disabled={!(linkMode ? link.trim() : file) || !canWrite}
              >
                {linkMode ? (
                  <Link2 size={16} aria-hidden="true" />
                ) : (
                  <Upload size={16} aria-hidden="true" />
                )}
                {recoveryAvailable ? '重试原上传' : '生成分片预览'}
              </Button>
            </div>
          </form>
        </SurfaceCard>
      ) : (
        <>
          <SurfaceCard>
            <div className={styles.content}>
              <Input
                id={titleId}
                name="title"
                label="文档标题"
                error={titleError}
                maxLength={512}
                value={title}
                disabled={previewControlsDisabled}
                onChange={(event) => {
                  setTitle(event.target.value)
                  setTitleError('')
                }}
              />
              {configValues && (
                <form
                  className={styles.content}
                  aria-labelledby={configHeadingId}
                  onSubmit={(event) => void regeneratePreview(event)}
                  noValidate
                >
                  <div className={styles.sectionHeading}>
                    <div>
                      <h3 id={configHeadingId}>本次分片参数</h3>
                      <p>这些参数仅用于当前文档。</p>
                    </div>
                  </div>
                  <ChunkConfigFields
                    values={configValues}
                    errors={configErrors}
                    disabled={previewControlsDisabled || !editableConfig}
                    onChange={(field, value) => {
                      setDraftConfig((draft) => ({
                        ...(draft ?? configValues),
                        [field]: value,
                      }))
                      setConfigErrors({})
                      setError('')
                      setInfo('')
                    }}
                  />
                  {editableConfig ? (
                    <>
                      {configDirty && !previewUnavailable && (
                        <InlineNotice>
                          参数已修改。下方显示上次的分片，请重新生成预览后再确认入库。
                        </InlineNotice>
                      )}
                      <div className={styles.actions}>
                        <Button
                          type="submit"
                          loading={pending === 'update'}
                          disabled={previewControlsDisabled || !configDirty}
                        >
                          重新生成预览
                        </Button>
                        {configDirty && (
                          <Button
                            variant="ghost"
                            disabled={previewControlsDisabled}
                            onClick={() => {
                              setDraftConfig(null)
                              setConfigErrors({})
                              setError('')
                            }}
                          >
                            放弃调整
                          </Button>
                        )}
                      </div>
                    </>
                  ) : (
                    <InlineNotice>当前预览的分片规则为只读。</InlineNotice>
                  )}
                </form>
              )}
              <dl className={styles.previewStats}>
                <div>
                  <dt>文件</dt>
                  <dd>
                    <FileText size={16} aria-hidden="true" />
                    {preview.filename}
                  </dd>
                </div>
                <div>
                  <dt>分片数</dt>
                  <dd>{preview.chunk_count.toLocaleString('zh-CN')}</dd>
                </div>
                <div>
                  <dt>Token 数</dt>
                  <dd>{preview.token_count.toLocaleString('zh-CN')}</dd>
                </div>
              </dl>
              <p className={styles.muted}>
                预览有效期至 {formatDate(preview.expires_at)}。
              </p>
              {[...new Set(preview.warnings.map(previewWarning))].map(
                (warning) => (
                  <InlineNotice key={warning}>{warning}</InlineNotice>
                ),
              )}
              {expired && (
                <InlineNotice tone="danger">
                  预览已过期，请重新生成预览。
                </InlineNotice>
              )}
              <div className={styles.formFooter}>
                <Button
                  disabled={Boolean(pending)}
                  onClick={() => void discard()}
                >
                  重新选择文件
                </Button>
                <div className={styles.actions}>
                  {(uncertain || lookupRequired) && (
                    <ButtonLink to={`${base}/documents`}>
                      查看文档列表
                    </ButtonLink>
                  )}
                  <Button
                    variant="primary"
                    loading={pending === 'commit'}
                    disabled={previewControlsDisabled || configDirty}
                    onClick={() => void commit()}
                  >
                    确认入库
                  </Button>
                </div>
              </div>
            </div>
          </SurfaceCard>
          {preview.chunks.slice(offset, offset + 10).map((chunk) => (
            <SurfaceCard key={chunk.position}>
              <div className={styles.chunkHeading}>
                <h3>
                  分片 {chunk.position + 1}
                  {chunk.heading_path.length > 0 && (
                    <span className={styles.muted}>
                      {' '}
                      · {chunk.heading_path.join(' / ')}
                    </span>
                  )}
                </h3>
                <span className="ui-number">{chunk.token_count} tokens</span>
              </div>
              <pre
                className={styles.chunkText}
                tabIndex={0}
                aria-label={`分片 ${chunk.position + 1} 预览`}
              >
                {chunk.content}
              </pre>
            </SurfaceCard>
          ))}
          {preview.chunks.length > 0 && (
            <Pagination
              label="预览分片分页"
              total={preview.chunks.length}
              offset={offset}
              limit={10}
              onChange={setOffset}
              loading={Boolean(pending)}
            />
          )}
        </>
      )}
    </section>
  )
}
