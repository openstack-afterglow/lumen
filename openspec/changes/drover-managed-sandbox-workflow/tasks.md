## Contract and design

- [x] Map current Lumen controller preflight, static Kubernetes profile and controller-only secret mount boundaries.
- [x] Map Drover async cluster creation, idempotency, operation recovery and kubeconfig grades from current source.
- [ ] Agree with Drover on a sandbox-ready least-privilege credential, namespace/runtime provisioning, qualification evidence format, provenance and lifetime; current generic `user`/`editor` and `admin` credentials cannot satisfy Lumen's existing preflight.
- [ ] Define operator-approved automatic qualification policy and trusted verifier; determine the explicit persisted generation, fenced ownership and migration design before coding external effects.

## Lumen implementation

- [x] Add controller-only protected service identity configuration and Kolla validation/mount isolation, preserving current service-account assignments.
- [x] Implement durable fenced Drover request/recovery with stable idempotency, operation observation, ambiguous-outcome quarantine and no blind retries.
- [ ] Validate and consume the agreed sandbox-ready connection without executing kubeconfig plugins, accepting untrusted paths, relaxing TLS or leaking credentials.
- [ ] Refresh credentials with replacement Kubernetes clients and safe in-flight drain; keep current preflight and trusted qualification gates.
- [ ] Implement verified cluster-generation activation, resource affinity, safe drain and owner-validated cleanup.

## Verification and documentation

- [ ] Exercise controller restarts, concurrent leaders, dropped SSE, duplicate intents, expired/revoked credentials and unsafe kubeconfig in deterministic tests.
- [ ] Exercise exact RBAC/qualification, token rotation, candidate failure, old-generation continuity, resource drain and uncertain deletion against isolated Kubernetes/Drover fixtures.
- [ ] Run scoped and required project gates; update architecture, operations, security, testing and changelog with source and actual evidence.
- [ ] Build affected images and execute supported architectures. Validate the canonical deployment path in an authorized non-production environment.
- [ ] Obtain the external Drover contract and actual qualified cluster, then verify real isolated agent sandbox creation, execution and cleanup. Do not mark live or production acceptance based on fixture results.
- [x] Integrate the work onto the 0.6.22 dev line (journal migration renumbered 032 to 042, managed pools excluded from sandbox tool selection, precheck merged with the renewable-source validation) and pass the contract, integration and system gates. Still not released or deployed.
