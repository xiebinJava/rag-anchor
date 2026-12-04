# RAGAnchor Knowledge Base Workspace Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove knowledge-base-specific entries from the global sidebar and rebuild the knowledge-base detail route as a self-contained workspace matching the supplied reference layout.

**Architecture:** Keep the console shell product-level and static. `KnowledgeBaseLayout` owns the selected knowledge base workspace header, truthful summary cards, route-aware tabs, refresh behavior, and nested outlet; existing document, source, job, settings, retrieval, and upload pages remain the content implementations. Add only frontend-only placeholder routes for the two reference tabs whose backend capabilities do not exist yet.

**Tech Stack:** React 19, React Router 7, TanStack Query 5, TypeScript, existing `--app-*` tokens, `ds-*` primitives, Vitest + Testing Library, Playwright visual regression.

**Spec:** `docs/superpowers/specs/2026-11-10-rag-anchor-knowledge-base-workspace-design.md`

## Global Constraints

- Do not add backend routes, database fields, API response fields, authentication behavior, or new dependencies.
- Preserve existing routes: `documents`, `retrieval`, `sources`, `jobs`, `settings`, and `upload`.
- Add only the frontend placeholder routes `knowledge-graph` and `permissions`; they must not call nonexistent APIs.
- The global sidebar must remain fixed: 概览、知识库、试用对话、设置.
- Do not render invented statistics: use `KnowledgeBaseData.document_count`; show `—` for unavailable 分片数 and Token 数.
- Workspace tabs are route navigation and must use `NavLink` semantics, not a local-state-only button tab.
- The reference's platform-specific document-source label remains the vendor-neutral UI label “知识源”.
- Use existing `PageHeader`, `StatCard`, `StatusBadge`, `Button`, `SurfaceCard`, and canonical `--app-*`/`ds-*` styles.
- All interactive controls remain at least 44px and keyboard accessible.
- The refresh action is read-only: it may invalidate/refetch queries but must never call reindex, sync, upload, or another write endpoint.
- Do not stage or modify unrelated user changes in the dirty checkout.

## Review Focus

- Direct navigation to `knowledge-graph`/`permissions` must render a truthful placeholder and survive browser refresh without API calls to nonexistent endpoints — covered by Task 3 route tests.
- A knowledge-base route must never add contextual links back into the global sidebar — covered by Task 1 shell test and Task 4 E2E.
- Refresh must not accidentally submit a write operation — covered by Task 2 API-call assertion.
- Missing chunk/token aggregate fields must render unavailable values instead of `0`, fake totals, or stale values — covered by Task 2 workspace-header test.
- Narrow viewports must keep all workspace tabs reachable without document-level horizontal overflow — covered by Task 4 Playwright mobile assertion and screenshot comparison.

---

### Task 1: Keep the global sidebar product-level

**Files:**
- Modify: `frontend/src/components/navigation/Sidebar.tsx`
- Modify: `frontend/src/layouts/ConsoleLayout.test.tsx`

**Interfaces:**
- Consumes: existing `SidebarProps`, `NavSection`, and product-level `NavigationItem` definitions.
- Produces: a sidebar whose menu tree is independent of `location.pathname` and knowledge-base ID.

- [ ] **Step 1: Replace the contextual-navigation test with a failing fixed-sidebar test**

  In `ConsoleLayout.test.tsx`, replace the test that expects 文档/检索测试/知识源/任务 in a knowledge-base route with assertions that:

  - `/console/knowledge-bases/kb-1/documents` still renders the fixed links 概览、知识库、试用对话、设置.
  - `知识资产` and `检索与证据` headings are absent.
  - 文档、知识源、任务、检索测试 links are absent from the sidebar.

- [ ] **Step 2: Run the focused test and verify it fails for the expected reason**

  Run: `npm --prefix frontend test -- --run src/layouts/ConsoleLayout.test.tsx`

  Expected: FAIL because `Sidebar` currently derives `assetItems` and `retrievalItems` from the current pathname.

- [ ] **Step 3: Remove contextual sidebar construction in `Sidebar.tsx`**

  Delete the pathname-based `knowledgeBaseId` helper, the knowledge-base-only icon imports, `assetItems`, `retrievalItems`, and their `NavSection` render calls. Keep the product-level workspace and system sections unchanged.

- [ ] **Step 4: Run the focused test and verify it passes**

  Run: `npm --prefix frontend test -- --run src/layouts/ConsoleLayout.test.tsx`

  Expected: PASS, including the existing mobile drawer, focus restoration, theme, logout, and canonical stylesheet tests.

- [ ] **Step 5: Commit the isolated shell change**

  ```bash
  git add frontend/src/components/navigation/Sidebar.tsx frontend/src/layouts/ConsoleLayout.test.tsx
  git commit -m "refactor(frontend): keep global navigation product-level"
  ```

### Task 2: Build the truthful knowledge-base workspace header

**Files:**
- Create: `frontend/src/features/knowledge-bases/KnowledgeBaseWorkspaceHeader.tsx`
- Test: `frontend/src/features/knowledge-bases/KnowledgeBaseWorkspaceHeader.test.tsx`
- Modify: `frontend/src/features/knowledge-bases/KnowledgeBaseLayout.tsx`
- Modify: `frontend/src/features/knowledge-bases/KnowledgeBaseDetailPage.test.tsx`
- Modify: `frontend/src/features/documents/DocumentListPage.tsx`
- Modify: `frontend/src/features/documents/DocumentListPage.test.tsx`

**Interfaces:**
- Consumes: `KnowledgeBaseData`, `IndexVersionBadge`, `PageHeader`, `PageActions`, `StatCard`, `StatusBadge`, `Button`, and `NavLink`.
- Produces:

  ```ts
  type KnowledgeBaseWorkspaceHeaderProps = {
    knowledgeBase: KnowledgeBaseData;
    isRefreshing: boolean;
    onRefresh: () => Promise<void>;
  };
  ```

  The component renders the back link, knowledge-base title/status, index version, four summary cards (文档、分片、Token、索引版本), 上传文档 action, and read-only 刷新 action. Values unavailable from `KnowledgeBaseData` are the literal `—`.

- [ ] **Step 1: Write failing header and refresh tests**

  Add tests that render the header/workspace with the existing `kb` fixture and assert:

  - the title and status render;
  - 文档 value is `2` from `document_count`;
  - 分片 and Token values are `—`;
  - the index version renders `idx_v1`;
  - 返回知识库 links to `/console/knowledge-bases`;
  - 上传文档 links to `/console/knowledge-bases/kb_demo/upload`;
  - clicking 刷新 invokes the callback and exposes a busy/disabled state while it resolves;
  - the workspace refresh path only causes GET requests and never a POST.
  - a non-empty `DocumentListPage` has no second toolbar upload link, while its empty state keeps the existing first-upload CTA.

- [ ] **Step 2: Run the tests and verify they fail for missing workspace behavior**

  Run: `npm --prefix frontend test -- --run src/features/knowledge-bases/KnowledgeBaseWorkspaceHeader.test.tsx src/features/knowledge-bases/KnowledgeBaseDetailPage.test.tsx src/features/documents/DocumentListPage.test.tsx`

  Expected: FAIL because the current layout has no summary cards, no back link, no refresh action, and no truthful unavailable metrics.

- [ ] **Step 3: Implement `KnowledgeBaseWorkspaceHeader`**

  Use existing primitives only. Keep the header's write actions limited to navigation links; implement 刷新 as a `Button` with `loading`/`disabled` state driven by `isRefreshing`. Do not add a new stat model or infer chunk/token totals.

- [ ] **Step 4: Implement workspace refresh in `KnowledgeBaseLayout`**

  Use `useQueryClient()` and await these read-only invalidations before clearing the loading state:

  ```ts
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: knowledgeBaseKeys.detail(id) }),
    queryClient.invalidateQueries({ queryKey: sourceKeys.bindings(id) }),
    queryClient.invalidateQueries({ queryKey: sourceKeys.syncRuns(id) }),
    queryClient.invalidateQueries({ queryKey: ["admin", "jobs", "list"] }),
  ]);
  ```

  The `knowledgeBaseKeys.detail(id)` key is intentionally used as a prefix so the current knowledge-base documents, chunk-config, and index-version queries are included. Do not call any mutation function.

- [ ] **Step 5: Replace the current knowledge-base header actions**

  Remove the conditional “设置/添加文档” header action logic. Render `KnowledgeBaseWorkspaceHeader` consistently for every nested knowledge-base route. The header owns the primary 上传文档 action and the document-list filter toolbar must no longer render a duplicate primary upload button; keep only the existing empty-state upload CTA for the no-documents recovery state.

- [ ] **Step 6: Run the focused tests and verify they pass**

  Run: `npm --prefix frontend test -- --run src/features/knowledge-bases/KnowledgeBaseWorkspaceHeader.test.tsx src/features/knowledge-bases/KnowledgeBaseDetailPage.test.tsx src/features/documents/DocumentListPage.test.tsx`

  Expected: PASS with no unexpected POST request during refresh.

- [ ] **Step 7: Commit the workspace header change**

  ```bash
  git add frontend/src/features/knowledge-bases/KnowledgeBaseWorkspaceHeader.tsx frontend/src/features/knowledge-bases/KnowledgeBaseWorkspaceHeader.test.tsx frontend/src/features/knowledge-bases/KnowledgeBaseLayout.tsx frontend/src/features/knowledge-bases/KnowledgeBaseDetailPage.test.tsx frontend/src/features/documents/DocumentListPage.tsx frontend/src/features/documents/DocumentListPage.test.tsx
  git commit -m "feat(frontend): add knowledge-base workspace header"
  ```

### Task 3: Align route tabs and add truthful placeholder pages

**Files:**
- Create: `frontend/src/features/knowledge-bases/KnowledgeBasePlaceholderPage.tsx`
- Test: `frontend/src/features/knowledge-bases/KnowledgeBasePlaceholderPage.test.tsx`
- Modify: `frontend/src/features/knowledge-bases/KnowledgeBaseLayout.tsx`
- Modify: `frontend/src/app/router.tsx`
- Modify: `frontend/src/features/knowledge-bases/KnowledgeBaseDetailPage.test.tsx`

**Interfaces:**
- Consumes: `NavLink` and the current nested route outlet.
- Produces:

  ```ts
  type KnowledgeBasePlaceholderPageProps = {
    title: "知识图谱" | "授权记录";
    description: string;
  };
  ```

  `KnowledgeBaseLayout` exports the route-tab definition with exact IDs and labels:
  `documents/文档`, `knowledge-graph/知识图谱`, `permissions/授权记录`, `settings/设置`, `jobs/日志`, `retrieval/召回测试`, `sources/知识源`.

- [ ] **Step 1: Write failing route and placeholder tests**

  Add tests that:

  - assert all seven tab links have the expected nested URLs and active state;
  - render `/knowledge-bases/kb_demo/knowledge-graph` and expect `知识图谱` plus `暂未接入`;
  - render `/knowledge-bases/kb_demo/permissions` and expect `授权记录` plus `暂未接入`;
  - assert the mock API receives only the knowledge-base detail GET and never a graph/permission request;
  - preserve the index redirect to `documents`.

- [ ] **Step 2: Run the tests and verify they fail**

  Run: `npm --prefix frontend test -- --run src/features/knowledge-bases/KnowledgeBasePlaceholderPage.test.tsx src/features/knowledge-bases/KnowledgeBaseDetailPage.test.tsx`

  Expected: FAIL because the current tab list has five entries and the router has no placeholder routes.

- [ ] **Step 3: Add the placeholder page and frontend-only routes**

  Add the two nested routes under `/knowledge-bases/:id`, render the placeholder page through `KnowledgeBaseLayout`, and keep the page read-only with no fake rows, stats, or action buttons.

- [ ] **Step 4: Convert the tab list to the exact route-aware information architecture**

  Use `NavLink` for every tab, preserve `aria-current="page"`, and use the existing `kb-tabs__link` styles. Do not replace these links with the local-state `Tabs` primitive.

- [ ] **Step 5: Run the tests and verify they pass**

  Run: `npm --prefix frontend test -- --run src/features/knowledge-bases/KnowledgeBasePlaceholderPage.test.tsx src/features/knowledge-bases/KnowledgeBaseDetailPage.test.tsx`

  Expected: PASS for all seven tabs, direct placeholder routes, no nonexistent API calls, and the documents default route.

- [ ] **Step 6: Commit the route and placeholder change**

  ```bash
  git add frontend/src/features/knowledge-bases/KnowledgeBasePlaceholderPage.tsx frontend/src/features/knowledge-bases/KnowledgeBasePlaceholderPage.test.tsx frontend/src/features/knowledge-bases/KnowledgeBaseLayout.tsx frontend/src/app/router.tsx frontend/src/features/knowledge-bases/KnowledgeBaseDetailPage.test.tsx
  git commit -m "feat(frontend): add knowledge-base workspace tabs"
  ```

### Task 4: Match the reference layout responsively and update visual acceptance

**Files:**
- Modify: `frontend/src/styles/console-system.css`
- Modify: `frontend/e2e/visual-regression.spec.ts`
- Update: `frontend/e2e/visual-regression.spec.ts-snapshots/documents-1440x900-desktop-1440-darwin.png`
- Update: `frontend/e2e/visual-regression.spec.ts-snapshots/documents-375x812-mobile-375-darwin.png`
- Update: `frontend/e2e/visual-regression.spec.ts-snapshots/jobs-1440x900-desktop-1440-darwin.png`
- Update: `frontend/e2e/visual-regression.spec.ts-snapshots/jobs-375x812-mobile-375-darwin.png`
- Update: `frontend/e2e/visual-regression.spec.ts-snapshots/retrieval-1440x900-desktop-1440-darwin.png`
- Update: `frontend/e2e/visual-regression.spec.ts-snapshots/retrieval-375x812-mobile-375-darwin.png`
- Update: `frontend/e2e/visual-regression.spec.ts-snapshots/settings-1440x900-desktop-1440-darwin.png`
- Update: `frontend/e2e/visual-regression.spec.ts-snapshots/settings-375x812-mobile-375-darwin.png`
- Update: `frontend/e2e/visual-regression.spec.ts-snapshots/upload-1440x900-desktop-1440-darwin.png`
- Update: `frontend/e2e/visual-regression.spec.ts-snapshots/upload-375x812-mobile-375-darwin.png`

**Interfaces:**
- Consumes: the Task 2 header class names and Task 3 `kb-tabs__link` route structure.
- Produces: a wide knowledge-base workspace with the reference hierarchy, no document-level horizontal overflow, and stable desktop/mobile screenshots.

- [ ] **Step 1: Add failing visual/overflow assertions**

  In the existing visual regression test for `/knowledge-bases/kb_synth_01/documents`, assert:

  - `知识资产` and `检索与证据` are absent;
  - `知识图谱`, `授权记录`, `设置`, `日志`, `召回测试`, and `知识源` are visible as workspace tabs;
  - the unavailable summary values are displayed as `—`;
  - on the 375px project, `document.documentElement.scrollWidth <= window.innerWidth`.

- [ ] **Step 2: Run the focused visual test and verify the new assertions/baseline fail**

  Run: `npm --prefix frontend run e2e -- e2e/visual-regression.spec.ts --grep "knowledge-base documents workspace" --output=/tmp/rag-anchor-kb-workspace-results`

  Expected: FAIL on the old five-tab structure and/or the old duplicated sidebar until the implementation and styles are updated.

- [ ] **Step 3: Implement responsive workspace styles**

  Add styles in `console-system.css` for:

  - the workspace summary header and stat-card grid;
  - wide content/table layout;
  - route tabs with horizontal scrolling and visible focus;
  - placeholder page empty state;
  - 1440px desktop and 375px mobile breakpoints.

  Keep every control on the existing 44px interaction floor and do not introduce a second token namespace.

- [ ] **Step 4: Run focused visual tests and update baselines after the assertions pass**

  Run: `npm --prefix frontend run e2e -- e2e/visual-regression.spec.ts --update-snapshots --output=/tmp/rag-anchor-kb-workspace-results`

  Expected: the affected desktop/mobile screenshots are regenerated and all visual assertions pass.

- [ ] **Step 5: Run the same visual tests without updating snapshots**

  Run: `npm --prefix frontend run e2e -- e2e/visual-regression.spec.ts --output=/tmp/rag-anchor-kb-workspace-compare`

  Expected: PASS without changing any baseline.

- [ ] **Step 6: Commit the visual acceptance change**

  ```bash
  git add frontend/src/styles/console-system.css frontend/e2e/visual-regression.spec.ts frontend/e2e/visual-regression.spec.ts-snapshots
  git commit -m "style(frontend): align knowledge-base workspace layout"
  ```

### Task 5: Full regression and implementation handoff

**Files:**
- Modify: none expected; fix only files owned by Tasks 1–4 if verification exposes a regression.
- Test: existing frontend unit, build, security, and live-auth suites.

**Interfaces:**
- Consumes: all route, component, and style changes from Tasks 1–4.
- Produces: a verified knowledge-base workspace with no backend contract changes.

- [ ] **Step 1: Run the full frontend unit suite**

  Run: `npm --prefix frontend test -- --run`

  Expected: all existing tests plus new sidebar, workspace header, placeholder, and route tests pass.

- [ ] **Step 2: Run typecheck, lint, and production build**

  Run: `npm --prefix frontend run typecheck`

  Run: `npm --prefix frontend run lint`

  Run: `npm --prefix frontend run build`

  Expected: all pass; existing dependency/bundle warnings may be recorded but are not silently ignored.

- [ ] **Step 3: Run security and hosting acceptance**

  Run: `npm --prefix frontend run e2e -- e2e/security-and-hosting.spec.ts --output=/tmp/rag-anchor-kb-security-results`

  Expected: all applicable desktop tests pass; existing mobile project skips remain explicit.

- [ ] **Step 4: Run live authentication/operations acceptance if the local API is available**

  Run: `E2E_LIVE_API=1 API_PROXY_TARGET=http://127.0.0.1:8000 npm --prefix frontend run e2e -- e2e/ops-and-auth.spec.ts --output=/tmp/rag-anchor-kb-live-results`

  Expected: live auth/ops tests pass; unrelated backend indexing/provider failures must be reported by name rather than hidden.

- [ ] **Step 5: Review the final diff and record the handoff**

  Run: `git diff --check`, `git status --short`, and `git diff --stat HEAD~N..HEAD` with the actual task commit range.

  Confirm no backend files, planning docs, generated unrelated artifacts, or existing user changes were staged.

  Record the commands and results in the local ignored SDD progress ledger. Do not create an empty commit when verification changes no tracked files.

