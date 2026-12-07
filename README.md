# Charmed Temporal UATs

Automated User Acceptance Tests (UATs) provide a mechanism to validate a set of assertions on a deployed Charmed Temporal. Such validations can help instill confidence in the stability of the deployment and can effectively be used as pre-flight checks before Temporal clients start using the deployment.

Charmed Temporal UATs are implemented as pytests. This repository surfaces a `justfile` that encapsulates targets to invoke individual categories of tests on a deployed Charmed Temporal. Furthermore, there are also targets that can be used in a test environment to deploy Charmed Temporal locally before executing the UAT.

**Note**: we intend to iterate on the UAT execution framework to make the experience of testing on an existing Charmed Temporal deployment smoother, more configurable and more friendly.

## Available UAT Categories

1. Temporal namespace isolation: Will start workflow runs in workers that are configured in separate Temporal namespaces. Assertions ensure workflows and their runs are scoped to the namespace they belong to.
2. Ingress: Will ensure that it is possible to access Temporal UI via Ingress (nginx) that is configured to use TLS.
3. Canonical Observability Stack (COS): Will ensure that Temporal server {metrics,alerts,dashboards,logs} are present in integrated COS. Also ensure Temporal worker {metrics,dashboards,logs} are present in integrated COS.
4. Authentication and authorization: Will enable Temporal's Google-OAuth-compatible authentication backed by OpenFGA and verify anonymous, invalid-credential, namespace-role, admin, UI, worker, TLS and scale-out behavior end to end.

## Dependency Requirements

Python >= 3.10, < 3.13
Juju >= 3.6

1. juju
2. k8s (registered as a cloud on juju) with load-balancer and ingress enabled
3. kubectl
4. just
5. rockcraft
6. jq
7. goss
8. uv
9. jubilant >= 1.13 (installed as a uv tool: `uv tool install jubilant`)

## Testing Architecture

We have `just` targets to deploy Charmed Temporal in 3 models (Temporal Server, Temporal Workers, and COS).

For each UAT, we use `goss` to implement pre-flight checks before UATs are executed. We use uv + tox to create virtual environments for the UATs. Each UAT is implemented as a pytest, and utilizes packages like `jubilant` and `lightkube` to interact with the underlying juju and k8s.

`juju wait-for` was removed in Juju 4, so application readiness checks (in the `justfile` and `*.goss.yaml`) use `jubilant wait`, a status-polling CLI that works on all Juju versions.

## Executing UATs

### On demand via CI (recommended)

UATs can be triggered manually from the GitHub Actions UI against a specific Charmhub channel risk. (e.g. `edge` → `beta` → `candidate` → `stable`).

The workflow will deploy a fresh Temporal stack using the specified channel (e.g. `1.31/candidate`) and run all UAT categories.

A nightly workflow (`nightly-juju4.yaml`) runs the same UATs every night against Juju `4.1/edge` via the team's shared `juju-nightly` workflow, deploying `postgresql-k8s` from `16/stable` with `--force` since `14/stable` does not support Juju 4.

### Locally (fresh environment)

```bash
sudo snap install concierge --classic
sudo snap install just --classic
sudo -E concierge prepare -p k8s --extra-snaps=astral-uv
sudo k8s set load-balancer.l2-mode=true load-balancer.cidrs=10.2.0.0/24
sudo k8s enable ingress load-balancer
sudo k8s kubectl config view --raw > ~/.kube/config
uv tool install tox
uv tool install "jubilant>=1.13.0"
just install-nginx-controller
just deploy-temporal [track] [worker_track] [risk]
just uats-{namespace-isolation,ingress,cos,auth}
```

The `track`, `worker_track`, and `risk` arguments are optional and default to `1.31`, `2.0`, and `edge` respectively. For example, to test against `1.31/beta`:

```bash
just deploy-temporal 1.31 2.0 beta
```
