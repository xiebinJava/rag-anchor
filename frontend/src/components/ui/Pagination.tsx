import { ChevronLeft, ChevronRight } from 'lucide-react'
import { Button } from './Button'
export function Pagination({
  total,
  offset,
  limit,
  onChange,
  loading = false,
  label = '列表分页',
}: {
  total: number
  offset: number
  limit: number
  onChange: (offset: number) => void
  loading?: boolean
  label?: string
}) {
  const lastOffset = Math.max(0, Math.floor((total - 1) / limit) * limit)
  return (
    <nav className="ui-pagination" aria-label={label}>
      <span className="ui-number" aria-live="polite">
        {total > 0 && offset < total && (
          <>
            {offset + 1}–{Math.min(offset + limit, total)} /{' '}
          </>
        )}
        共 {total.toLocaleString('zh-CN')} 条
      </span>
      <Button
        disabled={loading || offset <= 0}
        onClick={() =>
          onChange(Math.min(lastOffset, Math.max(0, offset - limit)))
        }
      >
        <ChevronLeft size={16} aria-hidden="true" />
        上一页
      </Button>
      <Button
        disabled={loading || offset + limit >= total}
        onClick={() => onChange(offset + limit)}
      >
        下一页
        <ChevronRight size={16} aria-hidden="true" />
      </Button>
    </nav>
  )
}
