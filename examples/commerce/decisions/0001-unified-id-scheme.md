---
status: accepted
date: 2026-12-16
---

# Use fully qualified Backstage entity references

## Context and Problem Statement

How can readers trace the same business concept across ownership, events,
contracts, metrics and authorization?

## Considered Options

- Extend Backstage entity references with declarations outside its catalog.
- Maintain a separate map from specification-specific identifiers.

## Decision Outcome

Use fully qualified Backstage-style references in typed fields. Derive their
identities from native fields and paths. Keep major versions in the schema
files and produce a reverse index when requested.

### Consequences

- CI checks renames against their references.
- Consumers can pin and replay released schema versions.
