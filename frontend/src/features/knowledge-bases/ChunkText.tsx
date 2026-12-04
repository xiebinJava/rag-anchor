import styles from './KnowledgeBaseDetail.module.css'

export function ChunkText({
  content,
  label,
}: {
  content: string
  label: string
}) {
  return (
    <pre className={styles.chunkText} tabIndex={0} aria-label={label}>
      {content}
    </pre>
  )
}
