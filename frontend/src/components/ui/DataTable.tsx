import { useId, type ReactNode } from 'react'
export type TableColumn<T> = {
  key: string
  label: string
  render: (item: T) => ReactNode
  className?: string
}
export function DataTable<T>({
  caption,
  columns,
  items,
  rowKey,
  loading = false,
}: {
  caption: string
  columns: TableColumn<T>[]
  items: T[]
  rowKey: (item: T) => string
  loading?: boolean
}) {
  const id = useId()
  return (
    <div
      className="ui-table-wrap"
      role="region"
      aria-label={caption}
      tabIndex={0}
    >
      <table
        className="ui-table"
        aria-labelledby={id}
        aria-busy={loading || undefined}
      >
        <caption id={id} className="visually-hidden">
          {caption}
        </caption>
        <thead>
          <tr>
            {columns.map((column) => (
              <th key={column.key} scope="col" className={column.className}>
                {column.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {items.map((item) => (
            <tr key={rowKey(item)}>
              {columns.map((column) => (
                <td key={column.key} className={column.className}>
                  {column.render(item)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
