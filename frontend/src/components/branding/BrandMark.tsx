export function BrandMark({
  className = '',
  decorative = false,
}: {
  className?: string
  decorative?: boolean
}) {
  return (
    <img
      className={className}
      src={`${import.meta.env.BASE_URL}static/brand/rag-anchor-mark.png`}
      alt={decorative ? '' : 'RAGAnchor'}
      width={64}
      height={64}
      draggable={false}
    />
  )
}
