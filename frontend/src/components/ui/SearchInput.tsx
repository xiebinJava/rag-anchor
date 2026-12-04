import { Search, X } from 'lucide-react'
import { Input, type InputProps } from './Input'
import { Button } from './Button'

type Props = Omit<
  InputProps,
  'value' | 'type' | 'startAdornment' | 'endAdornment'
> & { value: string; onClear?: () => void; clearLabel?: string }
export function SearchInput({
  value,
  onClear,
  clearLabel = '清除搜索',
  className = '',
  ...props
}: Props) {
  return (
    <Input
      {...props}
      hideLabel
      type="search"
      value={value}
      className={`ui-search-input ${className}`}
      startAdornment={<Search size={16} aria-hidden="true" />}
      endAdornment={
        value && onClear ? (
          <Button
            variant="ghost"
            className="ui-button--icon"
            aria-label={clearLabel}
            onClick={onClear}
          >
            <X size={15} aria-hidden="true" />
          </Button>
        ) : undefined
      }
    />
  )
}
