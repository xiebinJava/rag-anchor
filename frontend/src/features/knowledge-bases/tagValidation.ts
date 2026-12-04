export const documentTagLengthLimit = 40

export function tagFilterError(value: string) {
  if (Array.from(value.trim()).length > documentTagLengthLimit)
    return '标签最多 40 个字符。'
  return undefined
}
