## Why

Stdio-only registry entries cannot be configured as remote connectors. Operators need a repeatable way to approve selected entries for run-scoped execution without allowing the registry to choose executable code.

## What changes

- Install reviewed npm or PyPI dependencies with exact versions and artifact integrity locks in the canonical sandbox image.
- Collect a reviewable manifest candidate using the real image and production stdio handshake. Ignore upstream effect annotations; default to approval-gated `external_mutation`.
- Add bundled UI5 Web Components documentation tools. Keep the existing Filesystem, Playwright, and Markitdown profiles.
- Classify only exact reviewed registry/package identities as managed. Execution still requires protocol v2 and an enabled Kubernetes sandbox pool with the matching digest-pinned manifest.

## Out of scope

Arbitrary package installation, credential injection, runtime schema capture, unreviewed tools, database/API shape changes, and release or deployed-state changes.
