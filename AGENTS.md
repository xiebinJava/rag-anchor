## Agent skills

### Issue tracker

Issues and specs live as local Markdown files under `.scratch/`. See `docs/agents/issue-tracker.md`.

### Triage labels

Use the default labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

This is a single-context repo. See `GLOSSARY.md` and `docs/adr/` as described in `docs/agents/domain.md`.

### Product roadmap

For product, architecture, feature, planning, and implementation work, use the
[project boundaries](README.md#project-boundaries) and accepted decisions under
`docs/adr/`. When the private frozen roadmap is available at
`docs/superpowers/plans/2026-11-04-rag-anchor-core-capabilities-roadmap.md`, read it
as the product-level source of truth. Derive milestone designs, TDD plans, and
acceptance from those decisions. Update the affected design and plan before
implementing a change to an accepted product boundary.

### Project standards

When adding or changing Python code, tests, API behavior, ingestion, retrieval, answer generation, or observability, read `docs/agents/project-standards.md` before editing. It contains the required project layout, toolchain, test layers, error semantics, logging rules, and RAG quality gates.

### Frontend design governance

When adding, changing, reviewing, or styling anything under `frontend/`, first read `frontend/AGENTS.md` and `frontend/standards/README.md`. The standards under `frontend/standards/` replace the historical dated frontend migration specification. Use the specification's component, Token, interaction, responsive, accessibility, and acceptance rules as the source of truth. Do not create a parallel frontend design system or bypass an existing component without recording the reason and updating the affected contract.

### Open-source hygiene

Keep this repository public-safe and vendor-neutral. Do not add organization names, internal project names or codes, private URLs, tenant or employee identifiers, credentials, proprietary system names, or company-specific abbreviations to code, documentation, configuration, logs, or fixtures. Prefer generic terms such as `wiki`, `cloud_docs`, and `external_source`; use synthetic examples. Put vendor-specific or private deployment integrations behind optional adapters or outside this repository.
