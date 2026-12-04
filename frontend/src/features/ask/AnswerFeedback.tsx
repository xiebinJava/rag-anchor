import { useEffect, useRef, useState } from 'react'
import { Button, Checkbox, InlineNotice, Textarea } from '@/components/ui'
import {
  feedbackCategories,
  feedbackFailure,
  listFeedback,
  submitFeedback,
  type Feedback,
  type Submission,
} from '@/features/evaluation/feedbackApi'
import type { AnswerResult } from './api'
import styles from './AskPage.module.css'

type Category = (typeof feedbackCategories)[number][0]

export function AnswerFeedback({
  question,
  answer,
}: {
  question: string
  answer: AnswerResult
}) {
  const request = useRef<AbortController | null>(null)
  const [feedback, setFeedback] = useState<Feedback>()
  const [issue, setIssue] = useState(false)
  const [categories, setCategories] = useState<Category[]>([])
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const traceId = answer.traceId

  useEffect(() => {
    if (!traceId) return
    const recovery = new AbortController()
    void listFeedback({ trace_id: traceId, limit: 1 }, recovery.signal)
      .then(({ items }) => {
        if (!recovery.signal.aborted && !request.current && items[0])
          setFeedback((previous) => previous ?? items[0])
      })
      .catch(() => undefined)
    return () => {
      recovery.abort()
      request.current?.abort()
    }
  }, [traceId])

  async function send(rating: Submission['rating']) {
    if (!traceId || !answer.feedback_receipt || request.current) return
    const pending = new AbortController()
    request.current = pending
    setBusy(true)
    setError('')
    try {
      const row = await submitFeedback(
        traceId,
        {
          receipt: answer.feedback_receipt,
          question,
          answer: answer.answer ?? null,
          no_answer: answer.no_answer,
          rating,
          categories: rating === 'issue' ? categories : [],
          note: rating === 'issue' ? note : '',
          expected_revision: feedback?.review_revision,
        },
        pending.signal,
      )
      if (!pending.signal.aborted) {
        setFeedback(row)
        setIssue(false)
      }
    } catch (failure) {
      if (!pending.signal.aborted) setError(feedbackFailure(failure))
    } finally {
      request.current = null
      if (!pending.signal.aborted) setBusy(false)
    }
  }

  if (!traceId || !answer.feedback_receipt) return null
  const editable =
    !feedback ||
    feedback.status === 'acknowledged' ||
    feedback.status === 'pending'
  return (
    <section className={styles.feedback} aria-label="回答反馈">
      {feedback && (
        <p role="status">
          {feedback.rating === 'useful' ? '已标记有帮助' : '已提交问题反馈'}
        </p>
      )}
      {editable && (
        <div className={styles.feedbackActions}>
          <Button disabled={busy} onClick={() => void send('useful')}>
            有帮助
          </Button>
          <Button
            disabled={busy}
            aria-expanded={issue}
            onClick={() => setIssue(!issue)}
          >
            报告问题
          </Button>
        </div>
      )}
      {issue && editable && (
        <form
          className={styles.form}
          onSubmit={(event) => {
            event.preventDefault()
            void send('issue')
          }}
        >
          <fieldset className={styles.feedbackCategories}>
            <legend>问题类型</legend>
            {feedbackCategories.map(([category, label]) => (
              <Checkbox
                key={category}
                label={label}
                checked={categories.includes(category)}
                onChange={(event) =>
                  setCategories(
                    event.target.checked
                      ? [...categories, category]
                      : categories.filter((item) => item !== category),
                  )
                }
              />
            ))}
          </fieldset>
          <Textarea
            label="补充说明（选填）"
            rows={2}
            value={note}
            maxLength={1000}
            showCount
            onChange={(event) => setNote(event.target.value)}
          />
          <div className={styles.actions}>
            <Button
              type="submit"
              variant="primary"
              loading={busy}
              disabled={!categories.length}
            >
              提交反馈
            </Button>
          </div>
        </form>
      )}
      {error && <InlineNotice tone="danger">{error}</InlineNotice>}
    </section>
  )
}
