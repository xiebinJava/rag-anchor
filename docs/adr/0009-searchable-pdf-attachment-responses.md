---
status: accepted
---

# Return searchable PDF downloads as attachments

The owned import preview and the document revision each expose a dedicated authenticated download for a verified searchable PDF. Their 200 responses use a binary `application/pdf` response with an attachment filename, `Cache-Control: private, no-store`, and `X-Content-Type-Options: nosniff`. The OpenAPI contract describes the binary response and the administrator Bearer requirement.

Errors retain the [standard response envelope](0005-compatible-response-envelope-and-openapi-surface.md). Status and detail responses expose a download availability flag. The dedicated download checks ownership or revision access at request time, including preview expiry and document retirement.
