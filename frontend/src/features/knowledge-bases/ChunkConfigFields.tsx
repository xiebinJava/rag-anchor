import { Input } from '@/components/ui'
import type { ChunkConfigInput } from './api'
import styles from './KnowledgeBaseDetail.module.css'

export const chunkConfigSizeFields = [
  { key: 'target_tokens', label: '目标大小', hint: '优先按此大小组织分片。' },
  {
    key: 'overlap_tokens',
    label: '重叠大小',
    hint: '相邻分片的目标重叠量，小于目标大小。',
  },
  { key: 'min_tokens', label: '最小大小', hint: '较短内容在结构允许时合并。' },
  {
    key: 'max_tokens',
    label: '最大大小',
    hint: '目标大小与最小大小均不能超过此值。',
  },
] as const

type ChunkConfigField = (typeof chunkConfigSizeFields)[number]['key']
export type ChunkConfigValues = Record<ChunkConfigField, string>

export function chunkConfigValues(
  config: Record<string, unknown>,
): ChunkConfigValues {
  return {
    target_tokens: String(config.target_tokens ?? ''),
    overlap_tokens: String(config.overlap_tokens ?? ''),
    min_tokens: String(config.min_tokens ?? ''),
    max_tokens: String(config.max_tokens ?? ''),
  }
}

export function chunkConfigChanged(
  values: ChunkConfigValues,
  original: ChunkConfigValues,
) {
  return chunkConfigSizeFields.some(({ key }) => values[key] !== original[key])
}

export function isEditableChunkConfig(config: Record<string, unknown>) {
  return (
    config.strategy === 'structure' && config.token_counter === 'regex_word_v1'
  )
}

export function validateChunkConfig(values: ChunkConfigValues) {
  const data: ChunkConfigInput = {
    target_tokens: Number(values.target_tokens),
    overlap_tokens: Number(values.overlap_tokens),
    min_tokens: Number(values.min_tokens),
    max_tokens: Number(values.max_tokens),
    strategy: 'structure',
  }
  const errors: Record<string, string> = {}
  for (const { key } of chunkConfigSizeFields) {
    if (!Number.isSafeInteger(data[key]) || data[key] <= 0)
      errors[key] = '请输入正整数。'
  }
  if (!Object.keys(errors).length) {
    if (data.overlap_tokens >= data.target_tokens)
      errors.overlap_tokens = '重叠大小必须小于目标大小。'
    if (data.target_tokens > data.max_tokens)
      errors.target_tokens = '目标大小不能大于最大大小。'
    if (data.min_tokens > data.max_tokens)
      errors.min_tokens = '最小大小不能大于最大大小。'
  }
  return { data, errors }
}

export function focusChunkConfigError(
  form: HTMLFormElement,
  errors: Record<string, string>,
) {
  const first = chunkConfigSizeFields.find(({ key }) => errors[key])
  if (first)
    form.querySelector<HTMLInputElement>(`[name="${first.key}"]`)?.focus()
}

export function ChunkConfigFields({
  values,
  errors,
  disabled,
  onChange,
}: {
  values: ChunkConfigValues
  errors: Record<string, string>
  disabled: boolean
  onChange: (field: ChunkConfigField, value: string) => void
}) {
  return (
    <div className={styles.configGrid}>
      {chunkConfigSizeFields.map(({ key, label, hint }) => (
        <Input
          key={key}
          name={key}
          label={label + '（tokens）'}
          hint={hint}
          error={errors[key]}
          type="number"
          min={1}
          step={1}
          inputMode="numeric"
          required
          value={values[key]}
          disabled={disabled}
          onChange={(event) => onChange(key, event.target.value)}
        />
      ))}
    </div>
  )
}
