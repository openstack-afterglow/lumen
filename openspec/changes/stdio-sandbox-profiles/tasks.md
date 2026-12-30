## Implementation and local evidence

- [x] Install pinned tools and provide deterministic, fail-closed stdio schema collection.
- [x] Ship the curated UI5 offline documentation profile without changing the existing Markitdown approval boundary.
- [x] Update the managed catalog projection and validate pinned manifest bytes in controller and sandbox tests.
- [x] Build both canonical image architectures and compare real generated UI5 schemas with the committed profile.
- [x] Exercise all three UI5 operations offline on both architectures; validate existing Markitdown local conversion on native arm64.

Live gVisor, Kubernetes and production deployment are outside this change. See the image contract for local evidence and the Docker Desktop amd64 Markitdown emulation limit.
