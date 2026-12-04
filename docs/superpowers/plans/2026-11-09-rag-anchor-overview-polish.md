# RAGAnchor Overview Polish Implementation Plan

> Superseded before implementation by [the reference-layout workspace plan](2026-11-09-rag-anchor-overview-workspace.md). The supplied screenshot expanded this work from a small cleanup into a knowledge-base workspace redesign.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Remove duplicate navigation entry points and make the console overview page prioritize system health, index operations, knowledge bases, and recent work.

**Architecture:** Keep the existing `/console/*` routes, API calls, data mapping, and registered primitives unchanged. Remove the command-palette trigger and quick-actions toolbar at their owners, then tighten the existing overview layout with CSS and update page/visual tests to prove the new hierarchy.

**Tech Stack:** React 19, TypeScript, React Router, TanStack Query, Vitest, Testing Library, Playwright, CSS custom properties from the RAGAnchor design system.

**Spec:** `docs/superpowers/specs/2026-11-09-rag-anchor-frontend-design-system.md` (sections 7, 10.2, 11, 16, 17)

## Global Constraints

- Keep the `/console/*` route and API boundaries unchanged.
- Do not add a new API endpoint or fetch data that the overview does not already request.
- Use the existing sidebar as the only persistent console navigation entry point.
- Remove the command-palette trigger, keyboard listener, and mounted dialog from `ConsoleLayout`; leave the reusable command component files untouched unless the compiler or tests prove they are no longer safe to keep.
- Remove the overview quick-actions toolbar; do not hide it with CSS while keeping duplicate links in the DOM.
- Keep reindex as an explicit Action Zone and do not place it at the same visual level as ordinary navigation.
- Use existing RAGAnchor Tokens and components; do not add new visual Tokens or dependencies.
- Preserve accessible headings, labels, 44px interaction targets, keyboard focus, error states, and mobile stacking.
- Do not commit changes in this session unless the user explicitly asks for a commit.

## Review Focus

- Unauthenticated or partially loaded overview data must still render the same structural hierarchy without exposing secrets; covered by existing OverviewPage API fixtures and secret-safety test.
- Removing the command palette must not leave a `Ctrl/⌘K` listener or dialog in the DOM; covered by the console visual smoke assertion.
- Removing quick actions must not remove the sidebar navigation or reindex operation; covered by OverviewPage unit assertions and the overview visual flow.
- Mobile overview must not overflow when the quick toolbar is gone and the reindex controls wrap; covered by the 375px Playwright project.
- Reindex confirmation and API call semantics must remain unchanged; covered by the existing confirmation test.

### Task 1: Freeze the new overview contract in tests

**Files:**
- Modify: `frontend/src/features/overview/OverviewPage.test.tsx`
- Modify: `frontend/e2e/visual-regression.spec.ts`

**Interfaces:**
- Consumes: Existing `OverviewPage` fixture data and the static console host.
- Produces: Red assertions proving the command-palette trigger and overview quick-actions toolbar are absent while sidebar navigation and reindex remain available.

- [ ] **Step 1: Add the failing unit assertions**

  Rename the current quick-links test to describe overview navigation removal. Assert that there is no navigation named `快捷操作` and no page-level links named `上传文件`, `知识库`, `召回测试`, or `设置`; keep the existing reindex confirmation and POST assertions.

- [ ] **Step 2: Add the failing visual assertions**

  In the overview visual test, assert that `打开命令面板`, `搜索或跳转…`, and `快捷操作` are absent. Retain assertions for the overview heading, sidebar `概览`, synthetic knowledge base, index version, focus, hit target, contrast, and screenshot.

- [ ] **Step 3: Run the focused tests and confirm RED**

  Run:

  ```bash
  cd frontend
  npm run test -- --run src/features/overview/OverviewPage.test.tsx
  npm run build
  npm run e2e:visual -- --grep "overview shell"
  ```

  Expected: the new absence assertions fail against the current mounted command button and quick-actions toolbar.

### Task 2: Remove the duplicate command-palette entry point

**Files:**
- Modify: `frontend/src/layouts/ConsoleLayout.tsx`

**Interfaces:**
- Consumes: Existing `ConsoleLayout` session/logout behavior and sidebar navigation.
- Produces: A console shell with brand, user/logout actions, sidebar navigation, and page outlet; no command button, keyboard listener, or mounted `CommandPalette`.

- [ ] **Step 1: Remove command-palette state and imports**

  Remove `useCallback`, `useEffect`, `useState` usage that only supports the palette, the `CommandPalette`/route imports, `paletteOpen`, `closePalette`, and the `Ctrl/⌘K` listener. Keep all session, logout, navigation, and outlet behavior intact.

- [ ] **Step 2: Remove the topbar command button and dialog mount**

  Keep the brand and right-side account controls. Delete the `console-layout__cmd` button and the `CommandPalette` JSX at the bottom of the layout.

- [ ] **Step 3: Run the focused layout checks**

  Run the Task 1 unit and visual commands. Expected: the command-palette absence assertions pass, with no console/runtime errors.

### Task 3: Remove overview quick actions and preserve reindex behavior

**Files:**
- Modify: `frontend/src/features/overview/OverviewPage.tsx`
- Modify: `frontend/src/features/overview/OverviewPage.test.tsx`

**Interfaces:**
- Consumes: Existing `useOverviewData`, `useOverviewReindexMutation`, `Link`, `DataTable`, and `ConfirmDialog` interfaces.
- Produces: Overview content ordered as summary → reindex Action Zone → overview board, with existing knowledge-base, recent-job, recent-sync, and reindex behavior unchanged.

- [ ] **Step 1: Remove the quick-actions `<nav>`**

  Delete only the `overview-page__quick` navigation block and its four links. Do not replace it with hidden links or a new toolbar; the sidebar is the navigation source.

- [ ] **Step 2: Update the unit test contract**

  Remove expectations for the four quick links. Add explicit absence assertions and retain the reindex dialog, confirmation, POST path, and secret-safety coverage.

- [ ] **Step 3: Run the overview unit test**

  Run:

  ```bash
  cd frontend
  npm run test -- --run src/features/overview/OverviewPage.test.tsx
  ```

  Expected: PASS, including reindex confirmation and API behavior.

### Task 4: Tighten overview layout and remove dead quick-action styles

**Files:**
- Modify: `frontend/src/styles/globals.css`

**Interfaces:**
- Consumes: Existing overview class names, layout Tokens, `toolbar-card`, `action-zone`, `surface-card`, and responsive breakpoints.
- Produces: A denser but readable overview with no empty toolbar gap, clearer action-zone separation, stable 1440px layout, and stacked 375px layout.

- [ ] **Step 1: Remove obsolete quick-action selectors**

  Delete selectors that only target `.overview-page__quick`, while preserving shared selectors used by sources, filters, and other pages.

- [ ] **Step 2: Adjust overview spacing and action hierarchy**

  Keep the summary close to the page head, give the reindex Action Zone a deliberate separation from the summary, keep the board gap consistent with `--space-*`/existing layout values, and ensure the reindex selector/button wrap without horizontal overflow on mobile. Do not introduce new colors, gradients, or shadows.

- [ ] **Step 3: Run focused visual validation**

  Run:

  ```bash
  cd frontend
  npm run build
  npm run e2e:visual -- --grep "overview shell"
  ```

  Expected: desktop and mobile overview screenshots show no command button, no quick-actions card, no blank replacement gap, and a readable reindex Action Zone.

### Task 5: Full frontend acceptance

**Files:**
- Modify: `frontend/e2e/artifacts/overview-1440x900.png`
- Modify: `frontend/e2e/artifacts/overview-375x812.png`

**Interfaces:**
- Consumes: Completed Tasks 1–4.
- Produces: Updated visual evidence for desktop and mobile overview states.

- [ ] **Step 1: Run unit, type, lint, and build checks**

  ```bash
  cd frontend
  npm run test -- --run
  npm run typecheck
  npm run lint
  npm run build
  ```

- [ ] **Step 2: Run complete visual and security-hosting acceptance**

  ```bash
  cd frontend
  npm run e2e:visual
  npm run e2e:security
  ```

  Expected: all applicable tests pass; existing mobile security-hosting skips remain governed by the current Playwright project configuration.

- [ ] **Step 3: Inspect screenshots and diff hygiene**

  Review both overview artifacts for hierarchy, wrapping, focus visibility, and absence of the removed controls. Run `git diff --check`. Do not commit unless explicitly requested.

