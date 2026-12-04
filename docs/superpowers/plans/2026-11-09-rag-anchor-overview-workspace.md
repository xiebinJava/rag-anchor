# RAGAnchor Overview Workspace Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Rebuild the overview screen as an RAGAnchor knowledge-base workspace inspired by the supplied layout reference, without importing its brand or domain model.

**Architecture:** Keep existing API endpoints, routes, auth, and public query semantics. Refactor the console shell and overview around the knowledge-base workspace. The recent-jobs table may use one additive, nullable `created_by_username` field on the existing ops-status response, backed by a persisted enqueue-time admin ID; it must never infer historical operators from the current session.

**Tech Stack:** React 19, TypeScript, React Router, TanStack Query, Vitest, Testing Library, Playwright, existing RAGAnchor primitives and CSS Tokens.

**Spec:** `docs/superpowers/specs/2026-11-09-rag-anchor-overview-workspace-design.md`

## Global Constraints

- Do not add API endpoints or change query authentication or `/console/*` route boundaries. The single backward-compatible ops-status field `created_by_username` is an accepted response-shape exception.
- Use the supplied screenshot only for layout hierarchy; do not copy organization names, team concepts, private-library concepts, or proprietary copy.
- Remove the command-palette trigger, keyboard listener, and mounted dialog from `ConsoleLayout`; keep reusable command files only if they remain compiler-safe and unused.
- Remove the overview quick-actions toolbar; the sidebar is the persistent navigation source.
- Use existing `Button`, `Input`, `Select`, `StatusBadge`, `AsyncState`, `DataTable`, `PageHeader`, and `PageActions` where their contracts fit.
- Do not add a third-party icon package, gradient, new visual Token, or new backend endpoint.
- Keep reindex as a confirmed, secondary Action Zone; do not expose it as a card-level primary action.
- Keep all dynamic content as React text/DOM nodes and preserve existing secret-safety boundaries.
- Recent jobs show exactly knowledge base, operator, task, and status; legacy jobs without actor attribution display “未记录”.
- Do not commit changes in this session unless explicitly requested.

## Accepted follow-up: recent-job attribution and table fields

- Add nullable `jobs.created_by_admin_id` with an FK to `admins.id`; existing jobs remain NULL.
- Pass the authenticated admin ID from all task-enqueue routes into `JobService`.
- Extend `/api/v1/admin/ops/status` `OpsJobSummary` with nullable `created_by_username`, resolved from the stored admin ID. Keep the response envelope and existing fields unchanged.
- Map `knowledge_base_id` to the name in the already loaded knowledge-base catalog; do not expose fallback IDs in the table.
- Remove the visible DataTable caption while retaining the accessible name “最近任务”.
- Acceptance: four columns appear in the requested order; old jobs show “未记录”; new jobs show their actual creator; clicking the task name still opens its detail; “任务列表” is not visible.

## Review Focus

- The create entry must open the existing knowledge-base creation form through `?create=1`, not silently land on a list with no next action; covered by KnowledgeBaseListPage unit tests.
- Local filtering must not change API calls or make “no result” look like an empty database; covered by OverviewPage unit tests.
- Knowledge bases without active indexes must show a clear non-secret state; covered by card tests and fixtures.
- Long knowledge-base names and index IDs must wrap or scroll within cards without horizontal page overflow; covered by responsive visual tests.
- Removing the command palette must remove both the trigger and the keyboard behavior, not only hide the button; covered by shell visual checks.

### Task 1: Freeze the new workspace behavior in tests

**Files:**
- Modify: `frontend/src/features/overview/OverviewPage.test.tsx`
- Modify: `frontend/src/features/knowledge-bases/KnowledgeBaseListPage.test.tsx`
- Modify: `frontend/e2e/visual-regression.spec.ts`

**Interfaces:**
- Consumes: Existing overview and knowledge-base fixtures.
- Produces: Red tests for workspace header/create entry, local filtering, quick-action removal, command-palette removal, responsive cards, and preserved reindex behavior.

- [ ] **Step 1: Add OverviewPage red assertions**

  Assert the workspace title, create link `/knowledge-bases?create=1`, search label, status filter, card data, and absence of `快捷操作`/page-level duplicate links. Add a test that typing a knowledge-base name filters visible cards without adding an API request. Add a no-result test with a clear reset action.

- [ ] **Step 2: Add KnowledgeBaseListPage red assertion**

  Render at `/knowledge-bases?create=1` and assert the existing creation form is open. Keep existing create submission assertions unchanged.

- [ ] **Step 3: Update visual red assertions**

  Assert no command button, no `搜索或跳转…`, no quick-actions navigation, visible `知识库管理`, visible create entry, search/filter controls, and card layout evidence. Replace the old quick-link hit-target/focus assertions with card/link or index-action assertions.

- [ ] **Step 4: Run the focused tests and confirm RED**

  ```bash
  cd frontend
  npm run test -- --run src/features/overview/OverviewPage.test.tsx src/features/knowledge-bases/KnowledgeBaseListPage.test.tsx
  npm run build
  npm run e2e:visual -- --grep "overview shell"
  ```

  Expected: new workspace assertions fail against the current table/toolbar/command-palette implementation.

### Task 2: Simplify the console shell

**Files:**
- Modify: `frontend/src/layouts/ConsoleLayout.tsx`
- Modify: `frontend/src/styles/globals.css`

**Interfaces:**
- Consumes: Existing session/logout and sidebar navigation.
- Produces: RAGAnchor brand/sidebar plus account topbar, without command-palette trigger, listener, or mounted dialog.

- [ ] **Step 1: Remove command-palette state, listener, trigger, and mount**

  Keep the brand, account, logout, sidebar, and outlet. Remove only command-palette imports, state, `Ctrl/⌘K` listener, trigger button, and dialog JSX.

- [ ] **Step 2: Apply reference-inspired shell hierarchy**

  Move/extend the RAGAnchor brand identity into the sidebar header while keeping the existing navigation labels. Keep the topbar account area aligned right and remove styles used only by `.console-layout__cmd`.

- [ ] **Step 3: Run shell tests**

  Run the Task 1 focused commands. Expected: command-palette absence passes and sidebar/logout remain usable.

### Task 3: Add knowledge-base card and local filter composition

**Files:**
- Create: `frontend/src/features/overview/KnowledgeBaseCard.tsx`
- Create: `frontend/src/features/overview/KnowledgeBaseCard.test.tsx`
- Modify: `frontend/src/features/overview/OverviewPage.tsx`
- Modify: `frontend/src/features/overview/OverviewPage.test.tsx`

**Interfaces:**
- Consumes: `KnowledgeBaseData`, `StatusBadge`, `Link`, and existing RAGAnchor Tokens.
- Produces: A card with accessible name/status, document count, index-version display, and a `/knowledge-bases/{id}/documents` view link; OverviewPage owns search/status filtering state.

- [ ] **Step 1: Write card red tests**

  Assert active and non-active states, document count, missing-index copy `未建立索引`, long index ID text, and accessible view link.

- [ ] **Step 2: Implement `KnowledgeBaseCard`**

  Keep the component presentational. Use `StatusBadge`, a normal React `Link`, and text nodes; do not add edit/delete/reindex actions to the card.

- [ ] **Step 3: Replace the overview table with card grid and filters**

  Add `query` and `statusFilter` state, derive `visibleItems` from the loaded list, render the empty-filter state with a reset button, and preserve all existing summary, reindex, recent-job, recent-sync, loading, error, and secret-safety behavior.

- [ ] **Step 4: Run card and overview tests**

  ```bash
  cd frontend
  npm run test -- --run src/features/overview/KnowledgeBaseCard.test.tsx src/features/overview/OverviewPage.test.tsx
  ```

  Expected: PASS.

### Task 4: Make the create entry open the existing form

**Files:**
- Modify: `frontend/src/features/knowledge-bases/KnowledgeBaseListPage.tsx`
- Modify: `frontend/src/features/knowledge-bases/KnowledgeBaseListPage.test.tsx`

**Interfaces:**
- Consumes: Existing `useSearchParams`, create form, and `useCreateKnowledgeBaseMutation`.
- Produces: `/knowledge-bases?create=1` opens the current create form without changing the POST contract.

- [ ] **Step 1: Implement query-driven initial state**

  Initialize `creating` from `searchParams.get("create") === "1"`. Keep the current empty-list behavior, cancel behavior, form validation, and mutation behavior.

- [ ] **Step 2: Run KnowledgeBaseListPage tests**

  ```bash
  cd frontend
  npm run test -- --run src/features/knowledge-bases/KnowledgeBaseListPage.test.tsx
  ```

  Expected: PASS, including the new deep-link form test.

### Task 5: Style the workspace and responsive states

**Files:**
- Modify: `frontend/src/styles/globals.css`
- Modify: `frontend/e2e/visual-regression.spec.ts`

**Interfaces:**
- Consumes: Existing layout Tokens and component class contracts from Tasks 2–4.
- Produces: Reference-inspired workspace header, summary band, filter bar, 3/2/1-column card grid, secondary index action zone, and activity layout without gradients or new Tokens.

- [ ] **Step 1: Remove dead quick-action styles**

  Delete `.overview-page__quick`-only selectors while preserving shared source/filter selectors.

- [ ] **Step 2: Add workspace/card/filter styles**

  Use existing surface, border, spacing, typography, status, and focus Tokens. Add mobile wrapping and long-ID containment. Keep card actions limited to the view link.

- [ ] **Step 3: Run desktop and mobile visual tests**

  ```bash
  cd frontend
  npm run build
  npm run e2e:visual -- --grep "overview shell"
  ```

  Expected: 1440px shows the wide workspace and card grid; 375px shows a single-column flow with no horizontal overflow.

### Task 6: Full acceptance and visual review

**Files:**
- Modify: `frontend/e2e/artifacts/overview-1440x900.png`
- Modify: `frontend/e2e/artifacts/overview-375x812.png`

- [ ] **Step 1: Run unit, type, lint, build, visual, and security checks**

  ```bash
  cd frontend
  npm run test -- --run
  npm run typecheck
  npm run lint
  npm run build
  npm run e2e:visual
  npm run e2e:security
  ```

- [ ] **Step 2: Inspect screenshots and diff hygiene**

  Review the desktop/mobile overview screenshots for the requested hierarchy, no vendor/company copy, no command or quick-action entry, card readability, focus visibility, and no horizontal overflow. Run `git diff --check`. Do not commit unless explicitly requested.
