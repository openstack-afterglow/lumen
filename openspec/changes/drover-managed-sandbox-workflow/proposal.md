## Why

Lumen currently requires an operator-provisioned Kubernetes cluster and static controller configuration. The requested workflow instead has the Lumen controller request a K3s cluster from Drover and use the supplied Kubernetes connection to manage isolated agent sandboxes. Drover owns cluster provisioning, node runtime, network and security-group behavior; Lumen must not reimplement those internals.

## What Changes

- Add a controller-only Drover integration that authenticates as the dedicated project-scoped service identity, submits or recovers a uniquely identified cluster request, observes its durable operation, and obtains a Kubernetes connection.
- Adapt a Drover-provided sandbox-ready connection to Lumen's Kubernetes provider. Retain Lumen's sandbox isolation, explicit namespace ownership, runtime/CNI qualification and least-privilege preflight as activation gates.
- Support safe credential refresh and client replacement, deployment restart recovery, and an explicit verified transition between cluster generations. Continue managing only Lumen-owned sandbox resources; do not implement Drover's networking or cluster administration.
- Supersede the prior operator-storage-only restriction solely for the dedicated Drover password: permit a read-only controller-only root-owned secret mount. Never expose it to API, worker, sandbox, admission, logs, events or DB.

## External dependency and release gate

Current Drover `user`/`editor` kubeconfigs lack the permissions Lumen preflight requires; its `admin` kubeconfig is overly privileged and uses a different credential form. Current Drover also does not provide a Lumen-bound qualification report. Drover must provide a sandbox-ready, appropriately scoped connection and trusted qualification evidence through an agreed contract before this workflow can be end-to-end accepted. The Lumen implementation MUST fail closed rather than treat an ordinary kubeconfig or `ACTIVE` as qualification, fabricate evidence, or import a sibling checkout. This proposal does not implement Drover's side.

## Impact

Controller lifecycle and configuration, durable cluster-operation coordination, controller-only Kolla secrets and runtime profiles, Kubernetes client credential lifecycle, and tests/documentation are affected. Exact storage/migration and external API shapes require source-backed design before implementation. No production change is authorized by this proposal. Real cloud acceptance is separate from synthetic tests.
