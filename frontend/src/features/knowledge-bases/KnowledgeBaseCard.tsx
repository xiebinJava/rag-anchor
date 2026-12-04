import { ArrowRight, Blocks, BookOpen, FileText, Power } from 'lucide-react'
import { ActionMenu, ButtonLink, StatusBadge } from '@/components/ui'
import type { KnowledgeBase } from './api'
import styles from './KnowledgeBaseWorkspace.module.css'

export function KnowledgeBaseCard({
  item,
  onDeactivate,
}: {
  item: KnowledgeBase
  onDeactivate: (item: KnowledgeBase) => void
}) {
  const active = item.status === 'active'
  const available = active && Boolean(item.active_index_version_id)
  return (
    <article className={styles.card} aria-label={`${item.name}知识库`}>
      <header className={styles.cardHeader}>
        <span className={styles.cardIcon} aria-hidden="true">
          <BookOpen size={18} />
        </span>
        <div className={styles.cardCopy}>
          <h2 title={item.name}>{item.name}</h2>
          <p title={item.description}>{item.description || '暂无描述'}</p>
        </div>
      </header>
      <div className={styles.cardBody}>
        <div className={styles.cardMeta}>
          <StatusBadge tone={active ? 'success' : 'neutral'}>
            {active ? '活跃' : '已停用'}
          </StatusBadge>
          <span>
            创建于 {new Date(item.created_at).toLocaleDateString('zh-CN')}
          </span>
        </div>
        <dl className={styles.cardStats}>
          <div>
            <dt>
              <FileText size={14} aria-hidden="true" />
              文档
            </dt>
            <dd className="ui-number">
              {item.document_count.toLocaleString('zh-CN')}
            </dd>
          </div>
          <div>
            <dt>
              <Blocks size={14} aria-hidden="true" />
              分片
            </dt>
            <dd className="ui-number">
              {item.chunk_count?.toLocaleString('zh-CN') ?? '—'}
            </dd>
          </div>
        </dl>
        <footer className={styles.cardFooter}>
          <span className={available ? styles.available : styles.unavailable}>
            {available ? '可用于检索' : active ? '等待建立索引' : '已停用检索'}
          </span>
          <div className={styles.cardActions}>
            <ButtonLink
              to={`/knowledge-bases/${encodeURIComponent(item.id)}/documents`}
              aria-label={`查看${item.name}`}
            >
              查看
              <ArrowRight size={16} aria-hidden="true" />
            </ButtonLink>
            {active && (
              <ActionMenu
                label={`更多操作：${item.name}`}
                actions={[
                  {
                    id: 'deactivate',
                    label: '停用知识库',
                    icon: <Power size={16} aria-hidden="true" />,
                    tone: 'danger',
                    onSelect: () => onDeactivate(item),
                  },
                ]}
              />
            )}
          </div>
        </footer>
      </div>
    </article>
  )
}
