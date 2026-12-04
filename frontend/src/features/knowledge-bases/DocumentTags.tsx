import { useId, useRef, useState, type FormEvent } from 'react'
import { Button, Modal, StatusBadge, Textarea } from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import { updateDocumentTags, type DocumentItem } from './api'
import { isUncertainWrite } from './requestErrors'
import { documentTagLengthLimit } from './tagValidation'
import styles from './KnowledgeBaseDetail.module.css'

export function DocumentTagList({ tags }: { tags?: string[] }) {
  if (!tags?.length) return null
  return (
    <ul className={styles.documentTags} aria-label="文档标签">
      {tags.map((tag) => (
        <li key={tag}>
          <StatusBadge>{tag}</StatusBadge>
        </li>
      ))}
    </ul>
  )
}

export function EditDocumentTags({
  document,
  disabled,
  onSaved,
  onReload,
}: {
  document: DocumentItem
  disabled: boolean
  onSaved: (updated: DocumentItem) => void
  onReload: () => void
}) {
  const formId = useId()
  const requestPending = useRef(false)
  const form = useRef<HTMLFormElement>(null)
  const [expected, setExpected] = useState<string[] | null>(null)
  const [draft, setDraft] = useState('')
  const [error, setError] = useState('')
  const [locked, setLocked] = useState<{
    document: DocumentItem
    message: string
  } | null>(null)
  const refreshMessage = locked?.document === document ? locked.message : ''
  const [saving, setSaving] = useState(false)

  function open() {
    const tags = document.tags ?? []
    setExpected(tags)
    setDraft(tags.join('\n'))
    setError('')
  }

  function showFieldError(message: string) {
    setError(message)
    form.current?.querySelector('textarea')?.focus()
  }
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!expected || requestPending.current || refreshMessage || disabled)
      return
    const tags = draft
      .split(/[,，\n]/)
      .map((tag) => tag.trim())
      .filter(Boolean)
    if (
      tags.length > 12 ||
      tags.some((tag) => Array.from(tag).length > documentTagLengthLimit)
    ) {
      showFieldError('最多 12 个标签，每个标签最多 40 个字符。')
      return
    }
    requestPending.current = true
    setSaving(true)
    setError('')
    try {
      const updated = await updateDocumentTags(document.id, {
        tags,
        expected_tags: expected,
      })
      onSaved(updated)
      setExpected(null)
    } catch (issue) {
      if (
        issue instanceof ApiError &&
        issue.message === 'document_tags_changed'
      ) {
        setLocked({ document, message: '标签已被更新。刷新文档后再编辑。' })
      } else if (
        issue instanceof ApiError &&
        issue.message === 'document_tags_unavailable'
      ) {
        setLocked({
          document,
          message: '当前文档无法编辑标签，请刷新文档状态。',
        })
      } else if (issue instanceof ApiError && issue.status === 422) {
        showFieldError('请检查标签是否重复，或包含无效字符。')
      } else if (isUncertainWrite(issue)) {
        setLocked({
          document,
          message: '保存结果未确认，请先刷新文档核对标签。',
        })
      } else {
        setError('标签保存失败，请重试。')
      }
    } finally {
      requestPending.current = false
      setSaving(false)
    }
  }

  return (
    <div className={styles.actions}>
      <DocumentTagList tags={document.tags} />
      <Button onClick={open} disabled={disabled}>
        编辑标签
      </Button>
      {expected && (
        <Modal
          open
          title="编辑文档标签"
          dismissible={!saving}
          onClose={() => setExpected(null)}
          footer={
            <>
              <Button onClick={() => setExpected(null)} disabled={saving}>
                取消
              </Button>
              {refreshMessage ? (
                <Button
                  onClick={() => {
                    setExpected(null)
                    onReload()
                  }}
                >
                  刷新文档
                </Button>
              ) : (
                <Button
                  type="submit"
                  form={formId}
                  variant="primary"
                  disabled={saving || disabled}
                >
                  {saving ? '正在保存…' : '保存标签'}
                </Button>
              )}
            </>
          }
        >
          <form ref={form} id={formId} onSubmit={(event) => void submit(event)}>
            <Textarea
              label="文档标签"
              hint="每行输入一个标签，也可用逗号分隔。最多 12 个，每个最多 40 个字符。"
              value={draft}
              disabled={saving || Boolean(refreshMessage) || disabled}
              error={refreshMessage || error || undefined}
              onChange={(event) => {
                setDraft(event.target.value)
                setError('')
              }}
              rows={4}
            />
          </form>
        </Modal>
      )}
    </div>
  )
}
