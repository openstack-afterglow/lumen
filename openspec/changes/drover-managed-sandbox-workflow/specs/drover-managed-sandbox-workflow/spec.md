# Drover-managed sandbox workflow Specification

## ADDED Requirements

### Requirement: Controller-owned Drover environment
Lumen's controller/operator workflow MUST request and observe the configured sandbox cluster through Drover using the dedicated project-scoped service identity. Drover MUST own cluster provisioning, node runtime, network and security-group behavior. Chat admission, API, worker and sandbox processes MUST NOT receive the Drover password or create clusters.

#### Scenario: Create survives transport loss
- **WHEN** the create stream disconnects or times out after submission
- **THEN** Lumen reconciles the durable intent, stable idempotency key and operation/cluster state before any further effect, and MUST NOT blindly submit a duplicate create

#### Scenario: Multiple controllers race
- **WHEN** two controllers observe the same unfulfilled cluster intent
- **THEN** only the currently authorized fenced owner may initiate the effect, and an already-submitted effect must settle before ownership handoff

### Requirement: Controller-only credentials and renewal
The Drover service password MUST be supplied only via a protected, root-owned read-only controller secret mount. Kubernetes credentials MUST be scoped to the target sandbox namespace, handled as secrets, and refreshed before expiry. A refreshed credential MUST be verified and installed into a replacement client; updating a token file without replacing the in-memory client MUST NOT count as renewal.

#### Scenario: Password or token becomes invalid
- **WHEN** authentication or credential renewal fails
- **THEN** Lumen surfaces an actionable sanitized failure, avoids unlimited retries and does not initiate new sandbox effects after authority expires

#### Scenario: Untrusted kubeconfig requests execution
- **WHEN** a kubeconfig references exec/auth plugins, insecure TLS, local files, or an ambiguous context
- **THEN** Lumen rejects it without executing it or exposing its content

### Requirement: Qualified sandbox preflight
Lumen MUST activate a pool only after its existing sandbox preflight verifies a qualified target namespace, runtime, CNI evidence, isolation policies, pinned profile identity and least-privilege Kubernetes RBAC. Drover's cluster `ACTIVE` state or a generic kubeconfig MUST NOT be treated as this proof. Qualification evidence MUST be produced by an authorized verifier from real probes under an operator-approved policy and bound to the exact cluster and pool generation.

#### Scenario: Drover supplies workload-only credentials
- **WHEN** the issued kubeconfig lacks a required sandbox permission or has excessive permissions
- **THEN** preflight fails closed and Lumen does not enable the pool

#### Scenario: Runtime evidence does not match target
- **WHEN** the namespace UID, RuntimeClass, probe evidence or pool digest does not match the candidate generation
- **THEN** activation fails without replacing the previously active pool

### Requirement: Fenced cluster transition
Lumen MUST validate a new cluster generation before switching new sandbox admissions to it. Existing resources MUST remain bound to their original generation until drained and verified absent. Cluster cleanup MUST use Drover and MUST require proven ownership and explicit cleanup authority.

#### Scenario: Candidate fails preflight
- **WHEN** a replacement cluster is unavailable, unqualified or has invalid credentials
- **THEN** the existing generation remains selected and no old cluster is deleted

#### Scenario: Delete response is lost
- **WHEN** a Drover delete outcome is uncertain
- **THEN** Lumen observes the durable operation and resource state rather than blindly repeating a destructive request

### Requirement: Evidence distinguishes acceptance
The workflow MUST distinguish authored requirements, synthetic tests and live acceptance. Clean-state acceptance requires a Drover-provisioned qualified cluster, successful Lumen preflight and a real isolated agent sandbox execution and cleanup; `ACTIVE` or a Kubernetes API connection alone is insufficient.

#### Scenario: External sandbox-ready contract is unavailable
- **WHEN** Drover cannot supply a compatible credential and trusted qualification
- **THEN** Lumen reports the missing prerequisite and MUST NOT claim clean-state or production acceptance
