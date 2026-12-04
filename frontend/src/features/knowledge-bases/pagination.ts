import { useEffect } from 'react'

export function parsePageOffset(value: string | null, limit: number) {
  const offset = Number(value ?? 0)
  return Number.isSafeInteger(offset) && offset >= 0
    ? Math.floor(offset / limit) * limit
    : 0
}

export function usePageBounds(
  offset: number,
  limit: number,
  total: number | undefined,
  onChange: (offset: number) => void,
) {
  const lastOffset =
    total === undefined
      ? offset
      : Math.max(0, Math.floor((total - 1) / limit) * limit)
  useEffect(() => {
    if (offset > lastOffset) onChange(lastOffset)
  }, [offset, lastOffset, onChange])
  return offset > lastOffset
}
