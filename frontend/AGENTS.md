# Frontend development rules

Before changing frontend code, read [the standards index](standards/README.md).
Read design-system.md for tokens/layout/typography, components.md for component
work, and architecture.md for routes, requests, authentication or build changes.

- The standards under this directory replace the historical frontend migration
  specification. Use src/styles/tokens.css as the executable token source.
- Build pages from shared UI and layout components. Introduce a new component
  contract before adding a new shared primitive.
- Keep component selectors in src/styles/components.css and shell selectors in
  src/styles/layout.css; feature styling belongs next to its feature. Extend the
  owning rule instead of appending override layers.
- Keep HTTP details in lib/api and domain mapping in features. UI components
  receive data through props. Preserve the backend envelope and Bearer protocol.
- The current rebuild includes engineering foundations, local administrator
  login and the knowledge-base list/detail workspace. Read the detail workspace
  contract for documents, uploads, chunk configuration, indexes and jobs.
  Reference screenshots guide layout;
  existing tokens and component standards determine all design elements.
  Add the remaining business pages only for an explicitly scoped task.
- Handoff must report commands actually run, runtime URL, and any unverified
  behavior. Never label a build as browser verification.
