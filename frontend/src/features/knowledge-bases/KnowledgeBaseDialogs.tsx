import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { Button, InlineNotice, Input, Modal, Textarea } from '@/components/ui'
import {
  createKnowledgeBase,
  deactivateKnowledgeBase,
  type KnowledgeBase,
} from './api'
import styles from './KnowledgeBaseWorkspace.module.css'

export function CreateKnowledgeBaseDialog({
  open,
  onClose,
  onCreated,
}: {
  open: boolean
  onClose: () => void
  onCreated: (item: KnowledgeBase) => void
}) {
  const formId = useId()
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [nameError, setNameError] = useState('')
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  function close() {
    if (request.current) return
    setName('')
    setDescription('')
    setNameError('')
    setError('')
    onClose()
  }
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (request.current) return
    if (!name.trim()) {
      setNameError('请输入知识库名称')
      event.currentTarget.querySelector('input')?.focus()
      return
    }
    const controller = new AbortController()
    request.current = controller
    setPending(true)
    setError('')
    try {
      const item = await createKnowledgeBase(
        { name: name.trim(), description: description.trim() },
        controller.signal,
      )
      if (controller.signal.aborted) return
      request.current = null
      onCreated(item)
      close()
    } catch {
      if (!controller.signal.aborted) setError('创建失败，请稍后重试。')
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }
  return (
    <Modal
      open={open}
      title="创建知识库"
      onClose={close}
      dismissible={!pending}
      footer={
        <>
          <Button disabled={pending} onClick={close}>
            取消
          </Button>
          <Button
            variant="primary"
            type="submit"
            form={formId}
            loading={pending}
          >
            {pending ? '正在创建…' : '创建知识库'}
          </Button>
        </>
      }
    >
      <form
        id={formId}
        className={styles.dialogForm}
        onSubmit={(event) => void submit(event)}
        noValidate
      >
        {error && <InlineNotice tone="danger">{error}</InlineNotice>}
        <Input
          label="知识库名称"
          name="knowledge-base-name"
          placeholder="例如：产品知识库"
          autoComplete="off"
          required
          maxLength={255}
          value={name}
          error={nameError}
          disabled={pending}
          onChange={(event) => {
            setName(event.target.value)
            setNameError('')
          }}
        />
        <Textarea
          label="知识库描述"
          placeholder="描述知识库的内容或用途（可选）"
          rows={4}
          maxLength={2000}
          showCount
          value={description}
          disabled={pending}
          onChange={(event) => setDescription(event.target.value)}
        />
      </form>
    </Modal>
  )
}

export function DeactivateKnowledgeBaseDialog({
  item,
  onClose,
  onDeactivated,
}: {
  item: KnowledgeBase
  onClose: () => void
  onDeactivated: (item: KnowledgeBase) => void
}) {
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  async function confirm() {
    if (request.current) return
    const controller = new AbortController()
    request.current = controller
    setPending(true)
    setError('')
    try {
      const result = await deactivateKnowledgeBase(item.id, controller.signal)
      if (controller.signal.aborted) return
      onDeactivated(result)
      onClose()
    } catch {
      if (!controller.signal.aborted) setError('停用失败，请稍后重试。')
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }
  return (
    <Modal
      open
      title="停用知识库"
      onClose={onClose}
      dismissible={!pending}
      footer={
        <>
          <Button disabled={pending} onClick={onClose}>
            取消
          </Button>
          <Button
            variant="danger"
            loading={pending}
            onClick={() => void confirm()}
          >
            {pending ? '正在停用…' : '确认停用'}
          </Button>
        </>
      }
    >
      <div className={styles.dialogForm}>
        {error && <InlineNotice tone="danger">{error}</InlineNotice>}
        <p>确定停用“{item.name}”吗？</p>
        <p className={styles.description}>
          停用后，该知识库将不再参与检索，已有文档会保留。当前控制台暂不提供重新启用功能。
        </p>
      </div>
    </Modal>
  )
}
