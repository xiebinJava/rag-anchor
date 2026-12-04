import { useId, useLayoutEffect, useRef, useState, type FormEvent } from 'react'
import { Button, Input, InlineNotice, Modal, Select } from '@/components/ui'
import { useKnowledgeBases } from '@/features/knowledge-bases/useKnowledgeBases'
import { ApiError, type ApiValidationIssue } from '@/lib/api/client'
import {
  validateEvaluationUpload,
  type EvaluationDataset,
  type EvaluationPreview,
} from './api'
import { EvaluationDocumentScope } from './EvaluationDocumentScope'
import styles from './EvaluationPage.module.css'

const fields: Record<string, string> = {
  case_id: '题号',
  document_ids: '限定文档 ID',
  user_input: '问题',
  reference: '参考答案',
  expected_document: '预期文档',
  equivalent_anchors: '等价原文',
  evidence_anchor: '原文依据',
  expected_no_answer: '是否应无答案',
  source_knowledge_base_id: '标注知识库',
  file: '评测文件',
  name: '评测集名称',
}

function issueLabel(issue: ApiValidationIssue) {
  const row = issue.loc.length === 4 ? issue.loc[2] : undefined
  const field = issue.loc.at(-1) ?? ''
  const paired =
    /^(expected_document|evidence_anchor|equivalent_anchors)_([2-5])$/.exec(
      field,
    )
  const label = paired
    ? fields[paired[1]] + paired[2]
    : (fields[field] ?? (row ? '第 ' + field + ' 列' : '文件'))
  return (row ? '第 ' + row + ' 行 · ' : '') + label + ' · ' + issue.msg
}

export function DatasetImportDialog({
  dataset,
  onClose,
  onSave,
  onSaved,
}: {
  dataset?: EvaluationDataset
  onClose: () => void
  onSave: (
    file: File,
    source: string,
    name: string,
  ) => Promise<{ datasetId: string; versionId: string } | null>
  onSaved: (datasetId: string, versionId: string) => void
}) {
  const libraries = useKnowledgeBases()
  const formId = useId()
  const [name, setName] = useState('')
  const [source, setSource] = useState(
    dataset?.latest_version.source_knowledge_base_id ?? '',
  )
  const [file, setFile] = useState<File | null>(null)
  const [preview, setPreview] = useState<EvaluationPreview | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<ApiError | null>(null)
  const request = useRef<AbortController | null>(null)
  useLayoutEffect(() => () => request.current?.abort(), [])
  const saving = pending && preview !== null
  const options = libraries.items
    .filter((library) => library.status === 'active')
    .map((library) => ({ value: library.id, label: library.name }))
  const selected = options.some((option) => option.value === source)
    ? source
    : ''
  const issues = error?.validationIssues ?? []

  function resetValidation() {
    setError(null)
    setPreview(null)
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!file || !selected || request.current || (!dataset && !name.trim()))
      return
    const controller = new AbortController()
    request.current = controller
    const { signal } = controller
    setPending(true)
    setError(null)
    try {
      if (!preview) {
        const checked = await validateEvaluationUpload(file, selected, signal)
        if (!signal.aborted) setPreview(checked)
        return
      }
      // The save can commit after this dialog closes. The page tracks its outcome.
      const saved = await onSave(file, selected, dataset?.name ?? name.trim())
      if (signal.aborted) return
      if (saved) onSaved(saved.datasetId, saved.versionId)
      else onClose()
    } catch (cause) {
      if (signal.aborted) return
      setPreview(null)
      setError(
        cause instanceof ApiError ? cause : new ApiError('评测集导入失败'),
      )
    } finally {
      request.current = null
      if (!signal.aborted) setPending(false)
    }
  }

  const message =
    error?.reason === 'evaluation_document_scope_unavailable'
      ? '限定范围内有文档已停用、删除或未发布。'
      : error?.status === 413
        ? '文件或表格超出导入上限，请缩小文件后重试。'
        : error?.status === 403
          ? '标注知识库或文档当前不可访问。'
          : error?.status === 409
            ? '标注来源已变化，请重新校验。'
            : '表格未能导入，请检查后重试。'

  return (
    <Modal
      open
      title={dataset ? '导入新版本' : '导入评测集'}
      onClose={onClose}
      dismissible={!saving}
      footer={
        <>
          <Button onClick={onClose} disabled={saving}>
            取消
          </Button>
          <Button
            variant="primary"
            type="submit"
            form={formId}
            loading={pending}
            disabled={!file || !selected || (!dataset && !name.trim())}
          >
            {preview ? '确认导入' : '校验表格'}
          </Button>
        </>
      }
    >
      <form
        id={formId}
        className={styles.form}
        onSubmit={(event) => void submit(event)}
      >
        {!dataset && (
          <Input
            label="评测集名称"
            value={name}
            maxLength={128}
            required
            disabled={pending}
            onChange={(event) => {
              setName(event.target.value)
              resetValidation()
            }}
          />
        )}
        <Select
          label="标注知识库"
          value={selected}
          required
          disabled={pending || libraries.loading}
          options={[
            { value: '', label: '请选择标注知识库', disabled: true },
            ...options,
          ]}
          onChange={(event) => {
            setSource(event.target.value)
            resetValidation()
          }}
        />
        {libraries.error && (
          <InlineNotice
            tone="danger"
            action={
              <Button onClick={() => void libraries.refresh()}>重试</Button>
            }
          >
            无法加载知识库。
          </InlineNotice>
        )}
        <Input
          label="评测文件"
          hint="支持 .xlsx 和 UTF-8 .csv，最大 10 MiB。最多 5 组必需证据。每组可在对应的等价原文列填写同一文档的其他原文，每行一段，最多 4 段。限定文档 ID 可填文档详情地址中的 ID，多个用逗号或换行分隔。留空时检索全库。"
          type="file"
          accept=".xlsx,.csv"
          className={styles.file}
          disabled={pending}
          required
          error={
            issues.some((issue) => issue.loc.includes('file'))
              ? '请修正下方的文件问题。'
              : undefined
          }
          onChange={(event) => {
            setFile(event.target.files?.[0] ?? null)
            resetValidation()
          }}
        />
        {preview && (
          <section aria-label="导入预览" className={styles.preview}>
            <InlineNotice>校验通过，共 {preview.case_count} 道题</InlineNotice>
            <ol className={styles.feedbackList}>
              {preview.cases.map((item) => {
                const equivalentCount =
                  (item.equivalent_anchors?.length ?? 0) +
                  (item.additional_evidence ?? []).reduce(
                    (sum, group) =>
                      sum + (group.equivalent_anchors?.length ?? 0),
                    0,
                  )
                return (
                  <li key={item.case_id}>
                    <strong>{item.case_id}</strong> {item.user_input}
                    <EvaluationDocumentScope documentIds={item.document_ids} />
                    {Boolean(item.additional_evidence?.length) && (
                      <span>
                        {' '}
                        · {(item.additional_evidence?.length ?? 0) + 1}{' '}
                        条必需证据
                      </span>
                    )}
                    {equivalentCount > 0 && (
                      <span> · {equivalentCount} 段等价原文</span>
                    )}
                  </li>
                )
              })}
            </ol>
          </section>
        )}
        {error && (
          <section aria-label="导入错误" className={styles.preview}>
            <InlineNotice tone="danger">{message}</InlineNotice>
            {issues.length > 0 && (
              <ul className={styles.feedbackList}>
                {issues.map((item, index) => (
                  <li key={index}>{issueLabel(item)}</li>
                ))}
              </ul>
            )}
          </section>
        )}
      </form>
    </Modal>
  )
}
