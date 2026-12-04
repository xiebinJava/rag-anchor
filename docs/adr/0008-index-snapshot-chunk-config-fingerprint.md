---
status: accepted
---

# Index configuration identifies the published snapshot

Knowledge-base defaults apply to new document revisions; existing revisions keep their original chunks and configuration. An index therefore describes the configurations in its actual snapshot, rather than the process default. Rebuilding must not reparse or relabel existing revisions.

A non-empty snapshot with one configuration keeps that configuration hash. Multiple distinct hashes use `set-v1:` followed by SHA-256 of UTF-8 canonical JSON with sorted keys, compact separators and the sorted unique hashes: `{"hashes":[...],"version":"chunk-config-set-v1"}`. Empty snapshots retain the constructor fallback. This preserves existing single-configuration indexes without a schema migration; historical indexes and missing revision configuration JSON are never rewritten.

Per-revision content/configuration hashes, chunk metadata, vector completeness, model/version/dimension checks and atomic compare-and-swap publication remain required. The configuration-set identifier does not identify document membership and cannot be replayed as a ChunkConfig; IndexVersion and its revision membership identify the snapshot. Empty revision hashes are rejected. Use a build-local value so rebuilding one knowledge base cannot change another build's expected configuration.
