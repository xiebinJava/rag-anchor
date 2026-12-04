export const textFormats = ['md', 'markdown', 'txt']

export function uploadExtension(file: File) {
  return file.name.match(/\.([a-z0-9]+)$/i)?.[1]?.toLowerCase()
}

export function formatFileLimit(bytes: number) {
  const mebibytes = bytes / (1024 * 1024)
  if (Number.isInteger(mebibytes))
    return `${mebibytes.toLocaleString('zh-CN')} MiB`
  const kibibytes = bytes / 1024
  if (Number.isInteger(kibibytes))
    return `${kibibytes.toLocaleString('zh-CN')} KiB`
  return `${bytes.toLocaleString('zh-CN')} 字节`
}
