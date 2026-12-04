# RAGAnchor Frontend Token Migration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Migrate the frontend runtime from the retired `--color-*` Dense Ops Token vocabulary to the canonical Evidence Cockpit Token contract without changing API or page behavior.

**Architecture:** Keep one runtime Token file at `frontend/src/styles/tokens.css`, replace legacy declarations and usages with the canonical `--rag-*`, spacing, typography, layout, radius, shadow, focus, and control Tokens, then remove direct semantic visual literals and gradients from shared CSS. Existing page structure remains unchanged; legacy page-specific spacing is tracked for cleanup while styles are extracted into the next component stage.

**Tech Stack:** CSS custom properties, Vite, React, TypeScript, Vitest, Playwright.

**Spec:** `docs/superpowers/specs/2026-11-09-rag-anchor-frontend-design-system.md` sections 5, 6, 15, 16, 17, and 18.

## Global Constraints

- `--rag-action` is the only primary action color and uses `#c00000`.
- `--rag-link` is the navigation, citation, and source-link color and uses `#0060bf`.
- Body text is at least 14px; only captions and technical metadata may use 12px.
- The spacing scale is based on 4px: 4, 8, 12, 16, 20, 24, 32, 40, and 48px.
- Controls have a minimum 44×44px interaction area.
- New frontend CSS must not declare or use the retired `--color-*` Token namespace.
- New frontend CSS must not add gradients, arbitrary brand colors, or unregistered shadow values.
- This plan changes frontend presentation only; it does not change routes, API contracts, authentication, or backend behavior.

## Review Focus

- Legacy `--color-*` variables remain in shared CSS: the contract test must fail until declarations and usages are removed.
- The original `--rag-action-hover` sample is translucent black, which is unsuitable as a solid button background: the canonical spec must define a solid hover value before runtime adoption.
- Direct colors, gradients, and unregistered font sizes remain in `globals.css`: the contract test must report the offending pattern rather than silently accepting a second visual source.
- Token changes break focus contrast or mobile geometry: the visual Playwright checks must cover 1440×900 and 375×812 with keyboard and contrast assertions.
- Build output or TypeScript paths are accidentally affected by the CSS-only migration: typecheck and a production Vite build must pass before handoff.

---

### Task 1: Freeze the runtime Token contract with failing tests

**Files:**
- Modify: `docs/superpowers/specs/2026-11-09-rag-anchor-frontend-design-system.md:191-238`
- Create: `frontend/src/test/design-tokens.test.ts`

**Interfaces:**
- Consumes: the canonical Token values in frontend design sections 5.3 and 6.
- Produces: static contract tests that later tasks must satisfy.

- [x] **Step 1: Write the failing Token contract tests**

  Add tests that read `src/styles/tokens.css` and `src/styles/globals.css` and assert:

  - required `--rag-*` action, link, ink, surface, border, status, evidence, and pending declarations exist with the exact spec values;
  - `--rag-action-hover` is a solid color suitable for a button state;
  - required spacing, typography, radius, shell, shadow, focus, and control declarations exist;
  - the frontend CSS contains no `--color-*` declaration or use;
  - shared CSS contains no `linear-gradient`, `radial-gradient`, or raw hex/rgb color literals outside `tokens.css`.

- [x] **Step 2: Run the focused test to verify it fails**

  Run: `npm run test -- --run src/test/design-tokens.test.ts`

  Expected: FAIL because the current runtime still declares and uses the retired Token namespace and the canonical `--rag-*` declarations are not present.

- [x] **Step 3: Correct the canonical hover Token contract**

  Change the spec's `--rag-action-hover` sample to a solid darker action color and document that hover/pressed states must remain readable on white and action surfaces. Keep the action base `#c00000` and link `#0060bf` unchanged.

### Task 2: Replace `tokens.css` with the canonical Token vocabulary

**Files:**
- Modify: `frontend/src/styles/tokens.css`
- Test: `frontend/src/test/design-tokens.test.ts`

**Interfaces:**
- Consumes: the values frozen in Task 1.
- Produces: one `:root` Token contract used by all frontend CSS.

- [x] **Step 1: Implement the canonical declarations**

  Replace the legacy `--color-*` declarations with the spec's `--rag-*` surface, text, action, link, status, evidence, pending, border, disabled, and hover Tokens. Add the exact 4px spacing scale, Open Sans/system font stack, 12/13/14/16/20/24px type roles, 2/4/8/full radii, canonical shadows, 216px desktop rail, 64px top bar, 1200px content width, and focus/control minimum Tokens.

- [x] **Step 2: Run the focused test to verify it passes for declarations**

  Run: `npm run test -- --run src/test/design-tokens.test.ts`

  Expected: the declaration assertions pass; usage and shared-CSS literal assertions may still fail until Task 3 is complete.

### Task 3: Migrate shared CSS usages and remove retired visual sources

**Files:**
- Modify: `frontend/src/styles/globals.css`
- Test: `frontend/src/test/design-tokens.test.ts`

**Interfaces:**
- Consumes: the Token names produced by Task 2.
- Produces: shared styles that reference only the canonical Token contract.

- [x] **Step 1: Replace legacy variable usages**

  Update `globals.css` to use the canonical semantic mapping: action/link/ink/surface/border/status/evidence Tokens for colors; canonical typography Tokens for text; canonical spacing, radius, shadow, shell, focus, and control Tokens for geometry. Do not preserve `--color-*` aliases after the usages are migrated.

- [x] **Step 2: Remove direct visual literals**

  Replace page-level raw colors and gradients with registered Tokens. Remove the existing login/background and brand gradients in favor of the documented surface hierarchy. Replace direct font sizes and nonzero radii with registered Tokens. Keep legacy page-specific spacing values only where changing them would be part of component extraction; track that cleanup as the next-stage component work rather than introducing new values.

- [x] **Step 3: Run the contract test to verify no legacy source remains**

  Run: `npm run test -- --run src/test/design-tokens.test.ts`

  Expected: PASS with no legacy Token names, gradients, or shared CSS color literals.

### Task 4: Verify frontend consumers remain type-safe and behaviorally unchanged

**Files:**
- Modify: only files identified by failing checks; do not change API or route files.
- Test: existing frontend unit and integration tests.

**Interfaces:**
- Consumes: migrated CSS contract from Task 3.
- Produces: unchanged React behavior with new presentation Tokens.

- [x] **Step 1: Run the complete frontend unit suite**

  Run: `npm run test -- --run`

  Expected: PASS with no test failures caused by missing CSS variables or changed component semantics.

- [x] **Step 2: Run typecheck and lint**

  Run: `npm run typecheck && npm run lint`

  Expected: both commands exit 0.

### Task 5: Verify production build and responsive visual acceptance

**Files:**
- Modify: only if verification finds a Token or CSS regression.
- Test: `frontend/e2e/visual-regression.spec.ts`, `frontend/e2e/helpers/a11y.ts`.

**Interfaces:**
- Consumes: the complete migrated CSS contract.
- Produces: verified desktop/mobile artifacts and no new console, static-resource, focus, or contrast failures.

- [x] **Step 1: Build the frontend**

  Run: `npm run build`

  Expected: TypeScript and Vite build complete successfully with assets under `/console/static/`.

- [x] **Step 2: Run visual and accessibility acceptance**

  Run: `npm run e2e:visual`

  Expected: `desktop-1440` and `mobile-375` pass; login, overview, retrieval, upload, and settings preserve keyboard, hit-target, contrast, CSP, and console-error checks.

- [x] **Step 3: Review generated screenshots**

  Inspect the generated artifacts for the same routes at 1440×900 and 375×812. Confirm the new surface hierarchy is visible, there are no gradients, no clipped focus rings, no horizontal page overflow, and primary actions remain visually distinct.

### Task 6: Close the Token migration contract

**Files:**
- Modify: `docs/superpowers/specs/2026-11-09-rag-anchor-frontend-design-system.md:1029-1063`
- Modify: `frontend/design-system/README.md`
- Modify: `frontend/src/styles/tokens.css`

**Interfaces:**
- Consumes: verification evidence from Tasks 1–5.
- Produces: documentation that identifies the Token migration as complete and records any remaining legacy compatibility work.

- [x] **Step 1: Update the component and migration registry**

  Mark the Token foundation as complete only if all contract tests, unit tests, typecheck, lint, build, and visual checks pass. If a legacy compatibility exception remains, list the exact variable and removal task instead of claiming completion.

  Known follow-up: legacy page-specific spacing and line-height literals in `frontend/src/styles/globals.css` will be removed as Button, Input, Select, Tabs, Status, and Dialog components are extracted in the next stage. They are not a second color, typography, radius, or shadow Token namespace.

- [x] **Step 2: Run the final verification set**

  Run: `npm run test -- --run && npm run typecheck && npm run lint && npm run build`

  Expected: all commands exit 0. Record any environment-specific build workaround separately from code correctness.

