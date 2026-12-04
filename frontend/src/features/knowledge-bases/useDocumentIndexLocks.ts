import { useState } from 'react'

type Target = { document_id: string; revision_id: string | null }
const storageKey = 'rag-anchor:uncertain-document-index'
let memory = new Set<string>()
let storeUnavailable = false

function read() {
  if (storeUnavailable) return new Set(memory)
  try {
    const saved: unknown = JSON.parse(
      sessionStorage.getItem(storageKey) ?? '[]',
    )
    if (Array.isArray(saved)) {
      return new Set(
        saved.filter((item): item is string => typeof item === 'string'),
      )
    }
  } catch {
    storeUnavailable = true
  }
  return new Set(memory)
}

export function useDocumentIndexLocks(knowledgeBaseId: string) {
  const [locks, setLocks] = useState(read)
  const key = (target: Target) =>
    JSON.stringify([knowledgeBaseId, target.document_id, target.revision_id])

  function mark(targets: Target[], uncertain: boolean) {
    const next = read()
    for (const target of targets) {
      if (uncertain) next.add(key(target))
      else next.delete(key(target))
    }
    memory = next
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(Array.from(next)))
    } catch {
      storeUnavailable = true
    }
    setLocks(next)
  }

  return { isLocked: (target: Target) => locks.has(key(target)), mark }
}
