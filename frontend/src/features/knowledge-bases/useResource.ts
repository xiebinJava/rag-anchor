import { useCallback, useEffect, useState } from 'react'

type State<T> = {
  key: string
  version: number
  attempt: number
  data: T | null
  error: Error | null
  loading: boolean
}
export function useResource<T>(
  key: string,
  load: (signal: AbortSignal) => Promise<T>,
  version = 0,
  retainOnError: boolean | ((error: Error) => boolean) = true,
) {
  const [attempt, setAttempt] = useState(0)
  const [state, setState] = useState<State<T>>({
    key,
    version,
    attempt,
    data: null,
    error: null,
    loading: true,
  })
  const reload = useCallback(() => setAttempt((value) => value + 1), [])
  const updateData = useCallback(
    (transform: (data: T) => T) =>
      setState((previous) =>
        previous.key === key && previous.data !== null
          ? { ...previous, data: transform(previous.data) }
          : previous,
      ),
    [key],
  )
  useEffect(() => {
    const controller = new AbortController()
    setState((previous) => ({
      key,
      version,
      attempt,
      data: previous.key === key ? previous.data : null,
      error: null,
      loading: true,
    }))
    void load(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted)
          setState({ key, version, attempt, data, error: null, loading: false })
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return
        const issue =
          error instanceof Error ? error : new Error('request failed')
        const keepData =
          typeof retainOnError === 'function'
            ? retainOnError(issue)
            : retainOnError
        setState((previous) => ({
          key,
          version,
          attempt,
          data: keepData && previous.key === key ? previous.data : null,
          error: issue,
          loading: false,
        }))
      })
    return () => controller.abort()
  }, [key, load, attempt, version, retainOnError])
  const current =
    state.key === key && state.version === version && state.attempt === attempt
  return {
    data: state.key === key ? state.data : null,
    error: state.key === key ? state.error : null,
    loading: !current || state.loading,
    current,
    reload,
    updateData,
  }
}

export function usePolling(
  { reload, loading }: { reload: () => void; loading: boolean },
  enabled: boolean,
  interval = 3000,
) {
  useEffect(() => {
    if (!enabled || loading) return
    let timer: number | undefined
    const schedule = () => {
      window.clearTimeout(timer)
      if (document.visibilityState === 'visible')
        timer = window.setTimeout(reload, interval)
    }
    schedule()
    document.addEventListener('visibilitychange', schedule)
    return () => {
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', schedule)
    }
  }, [enabled, interval, loading, reload])
}
