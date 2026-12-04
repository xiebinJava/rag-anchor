import styles from './EvaluationPage.module.css'

export function EvaluationDocumentScope({
  documentIds,
}: {
  documentIds?: string[] | null
}) {
  if (!documentIds?.length) return <span>全库</span>
  return (
    <details>
      <summary>限定 {documentIds.length} 份文档</summary>
      <ul className={styles.scopeIds}>
        {documentIds.map((id) => (
          <li key={id}>{id}</li>
        ))}
      </ul>
    </details>
  )
}
