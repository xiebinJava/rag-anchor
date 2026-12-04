import { lazy, Suspense, useEffect, useState } from 'react'
import {
  BrowserRouter,
  Navigate,
  Route,
  Routes,
  useLocation,
} from 'react-router-dom'
import {
  Activity,
  ClipboardCheck,
  Database,
  LogOut,
  MessageSquare,
} from 'lucide-react'
import { ThemeProvider } from '@/contexts/ThemeContext'
import { AppShell } from '@/layouts/AppShell'
import { SidebarNav } from '@/components/navigation/SidebarNav'
import { Button, FeedbackState, SurfaceCard } from '@/components/ui'
import { AuthProvider, useAuth } from '@/features/auth/AuthProvider'
import { LoginPage } from '@/features/auth/LoginPage'
import type { AskSession } from '@/features/ask/AskPage'

const AskPage = lazy(() =>
  import('@/features/ask/AskPage').then((module) => ({
    default: module.AskPage,
  })),
)
const AskHistoryPage = lazy(() =>
  import('@/features/ask/AskHistoryPage').then((module) => ({
    default: module.AskHistoryPage,
  })),
)
const OperationsPage = lazy(() =>
  import('@/features/operations/OperationsPage').then((module) => ({
    default: module.OperationsPage,
  })),
)
const EvaluationPage = lazy(() =>
  import('@/features/evaluation/EvaluationPage').then((module) => ({
    default: module.EvaluationPage,
  })),
)

const FeedbackReviewPage = lazy(() =>
  import('@/features/evaluation/FeedbackReviewPage').then((module) => ({
    default: module.FeedbackReviewPage,
  })),
)

const EvaluationComparePage = lazy(() =>
  import('@/features/evaluation/EvaluationComparePage').then((module) => ({
    default: module.EvaluationComparePage,
  })),
)
const EvaluationRecordsPage = lazy(() =>
  import('@/features/evaluation/EvaluationRecordsPage').then((module) => ({
    default: module.EvaluationRecordsPage,
  })),
)
const EvaluationRunPage = lazy(() =>
  import('@/features/evaluation/EvaluationRunPage').then((module) => ({
    default: module.EvaluationRunPage,
  })),
)

const KnowledgeBaseWorkspace = lazy(() =>
  import('@/features/knowledge-bases/KnowledgeBaseWorkspace').then(
    (module) => ({ default: module.KnowledgeBaseWorkspace }),
  ),
)

const KnowledgeBaseDetailLayout = lazy(() =>
  import('@/features/knowledge-bases/KnowledgeBaseDetailLayout').then(
    (module) => ({ default: module.KnowledgeBaseDetailLayout }),
  ),
)
const DocumentsPage = lazy(() =>
  import('@/features/knowledge-bases/DocumentsPage').then((module) => ({
    default: module.DocumentsPage,
  })),
)
const DocumentPage = lazy(() =>
  import('@/features/knowledge-bases/DocumentPage').then((module) => ({
    default: module.DocumentPage,
  })),
)
const UploadPage = lazy(() =>
  import('@/features/knowledge-bases/UploadPage').then((module) => ({
    default: module.UploadPage,
  })),
)
const DocumentReplacementPage = lazy(() =>
  import('@/features/knowledge-bases/UploadPage').then((module) => ({
    default: module.DocumentReplacementPage,
  })),
)
const ChunkConfigPage = lazy(() =>
  import('@/features/knowledge-bases/ChunkConfigPage').then((module) => ({
    default: module.ChunkConfigPage,
  })),
)
const IndexesPage = lazy(() =>
  import('@/features/knowledge-bases/IndexesPage').then((module) => ({
    default: module.IndexesPage,
  })),
)
const CloudSyncPage = lazy(() =>
  import('@/features/knowledge-bases/CloudSyncPage').then((module) => ({
    default: module.CloudSyncPage,
  })),
)
const RetrievalPage = lazy(() =>
  import('@/features/knowledge-bases/RetrievalPage').then((module) => ({
    default: module.RetrievalPage,
  })),
)
const JobsPage = lazy(() =>
  import('@/features/knowledge-bases/JobsPage').then((module) => ({
    default: module.JobsPage,
  })),
)

export function App() {
  return (
    <ThemeProvider>
      <BrowserRouter basename="/console">
        <AuthProvider>
          <ConsoleRoutes />
        </AuthProvider>
      </BrowserRouter>
    </ThemeProvider>
  )
}
function ConsoleRoutes() {
  const { session, signOut } = useAuth()
  const location = useLocation()
  const [signingOut, setSigningOut] = useState(false)
  const [askSession, setAskSession] = useState<AskSession | null>(null)
  const authToken = session?.token
  useEffect(() => setAskSession(null), [authToken])
  async function handleSignOut() {
    if (signingOut) return
    setSigningOut(true)
    try {
      await signOut()
    } finally {
      setSigningOut(false)
    }
  }
  const inConsole = Boolean(session) && location.pathname !== '/login'
  return (
    <AppShell
      sidebar={
        inConsole ? (
          <SidebarNav
            sections={[
              {
                label: '工作台',
                items: [
                  {
                    label: '知识库',
                    to: '/knowledge-bases',
                    icon: <Database size={17} />,
                  },
                  {
                    label: '知识问答',
                    to: '/ask',
                    icon: <MessageSquare size={17} />,
                  },
                  {
                    label: '质量评测',
                    to: '/evaluation',
                    icon: <ClipboardCheck size={17} />,
                  },
                  {
                    label: '运行状态',
                    to: '/operations',
                    icon: <Activity size={17} />,
                  },
                ],
              },
            ]}
          />
        ) : undefined
      }
      actions={
        session && (
          <>
            <span className="topbar__username">
              {session.username || '管理员'}
            </span>
            <Button
              variant="ghost"
              onClick={() => void handleSignOut()}
              loading={signingOut}
              aria-label="退出登录"
            >
              {!signingOut && <LogOut size={16} aria-hidden="true" />}
              <span className="topbar__logout-label">退出登录</span>
            </Button>
          </>
        )
      }
    >
      <Suspense
        fallback={<FeedbackState kind="loading" title="正在打开工作区…" />}
      >
        <Routes>
          <Route path="login" element={<LoginPage />} />
          <Route
            index
            element={
              <Navigate to={session ? '/knowledge-bases' : '/login'} replace />
            }
          />
          <Route
            path="ask"
            element={
              session ? (
                <AskPage session={askSession} setSession={setAskSession} />
              ) : (
                <Navigate to="/login" replace />
              )
            }
          />
          <Route
            path="ask/history"
            element={
              session ? <AskHistoryPage /> : <Navigate to="/login" replace />
            }
          />
          <Route
            path="operations"
            element={
              session ? <OperationsPage /> : <Navigate to="/login" replace />
            }
          />
          <Route
            path="evaluation"
            element={
              session ? <EvaluationPage /> : <Navigate to="/login" replace />
            }
          />
          <Route
            path="evaluation/feedback"
            element={
              session ? (
                <FeedbackReviewPage />
              ) : (
                <Navigate to="/login" replace />
              )
            }
          />
          <Route
            path="evaluation/compare"
            element={
              session ? (
                <EvaluationComparePage />
              ) : (
                <Navigate to="/login" replace />
              )
            }
          />
          <Route
            path="evaluation/runs"
            element={
              session ? (
                <EvaluationRecordsPage />
              ) : (
                <Navigate to="/login" replace />
              )
            }
          />
          <Route
            path="evaluation/runs/:runId"
            element={
              session ? <EvaluationRunPage /> : <Navigate to="/login" replace />
            }
          />
          <Route
            path="knowledge-bases"
            element={
              session ? (
                <KnowledgeBaseWorkspace />
              ) : (
                <Navigate to="/login" replace />
              )
            }
          />
          <Route
            path="knowledge-bases/:knowledgeBaseId"
            element={
              session ? (
                <KnowledgeBaseDetailLayout
                  onRetirementStarted={(knowledgeBaseId) =>
                    setAskSession((current) =>
                      current?.knowledgeBaseId === knowledgeBaseId &&
                      current.completed
                        ? { ...current, completed: null }
                        : current,
                    )
                  }
                />
              ) : (
                <Navigate to="/login" replace />
              )
            }
          >
            <Route index element={<Navigate to="documents" replace />} />
            <Route path="documents" element={<DocumentsPage />} />
            <Route path="documents/:documentId" element={<DocumentPage />} />
            <Route
              path="documents/:documentId/update"
              element={<DocumentReplacementPage />}
            />
            <Route path="upload" element={<UploadPage />} />
            <Route path="chunking" element={<ChunkConfigPage />} />
            <Route path="indexes" element={<IndexesPage />} />
            <Route path="retrieval" element={<RetrievalPage />} />
            <Route path="cloud-sync" element={<CloudSyncPage />} />
            <Route path="jobs" element={<JobsPage />} />
            <Route
              path="*"
              element={
                <FeedbackState kind="empty" title="该知识库功能页面不存在" />
              }
            />
          </Route>
          <Route
            path="*"
            element={
              session ? (
                <SurfaceCard>
                  <h1>页面尚未接入</h1>
                  <p>请从左侧知识库进入工作区。</p>
                </SurfaceCard>
              ) : (
                <Navigate to="/login" replace />
              )
            }
          />
        </Routes>
      </Suspense>
    </AppShell>
  )
}
