import { useCallback, useEffect, useRef, useState } from 'react'
import { listKnowledgeBases, type KnowledgeBase } from './api'

export function useKnowledgeBases() {
  const [items, setItems] = useState<KnowledgeBase[]>([])
  const [loading, setLoading] = useState(true)
  const [loaded, setLoaded] = useState(false)
  const [error, setError] = useState(false)
  const request = useRef<AbortController | null>(null)
  const refresh = useCallback(async () => {
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    setLoading(true)
    setError(false)
    try {
      const next = await listKnowledgeBases(controller.signal)
      if (!controller.signal.aborted) {
        setItems(next)
        setLoaded(true)
      }
    } catch {
      if (!controller.signal.aborted) setError(true)
    } finally {
      if (!controller.signal.aborted) setLoading(false)
    }
  }, [])
  useEffect(() => {
    void refresh()
    return () => request.current?.abort()
  }, [refresh])
  const upsert = useCallback((item: KnowledgeBase) => {
    setItems((current) =>
      current.some((existing) => existing.id === item.id)
        ? current.map((existing) => (existing.id === item.id ? item : existing))
        : [...current, item],
    )
    setLoaded(true)
  }, [])
  return { items, loaded, loading, error, refresh, upsert }
}
