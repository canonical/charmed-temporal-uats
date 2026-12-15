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
10. terraform >= 1.12.2
11. tflint (only for `just tf-lint`)

## Testing Architecture

We have `just` targets to deploy Charmed Temporal in 3 models (Temporal Server, Temporal Workers, and COS).

The deployment is done with Terraform (`terraform/`). It uses the `charmed-temporal` module from [charmed-temporal-solutions](https://github.com/canonical/charmed-temporal-solutions), which splits the Temporal server into `temporal-frontend`, `temporal-history`, `temporal-matching` and `temporal-worker`, and connects them to `postgresql-k8s` through `pgbouncer`. The `terraform/` configuration also deploys the Temporal workers, COS Lite, the UI ingress and the self-signed certificates, and creates the cross-model integrations. `just deploy-temporal` packs the worker rocks, pushes them to a local registry, runs `just destroy` to remove any previous deployment, creates the models and runs `just apply` (which always runs a fresh `terraform init`).

`deploy-temporal` also runs temporary workarounds, described in the `justfile`:

- `create-health-check-alias`: `temporal-k8s` checks its health against the hard-coded `temporal-k8s:7236`, which does not exist with the module's app names, so Kubernetes restarts the server containers about every 15 minutes. A `temporal-k8s` Service pointing at `temporal-frontend` keeps the check passing.
- `recreate-db-relations`: database users created before the schema migration have no access to the Temporal tables, so the relations of the other server applications are re-created after the migration.

For each UAT, we use `goss` to implement pre-flight checks before UATs are executed. We use uv + tox to create virtual environments for the UATs. Each UAT is implemented as a pytest, and utilizes packages like `jubilant` and `lightkube` to interact with the underlying juju and k8s.

`juju wait-for` was removed in Juju 4, so application readiness checks (in the `justfile` and `*.goss.yaml`) use `jubilant wait`, a status-polling CLI that works on all Juju versions.

## Executing UATs

### On demand via CI (recommended)

UATs can be triggered manually from the GitHub Actions UI against a specific Charmhub channel risk. (e.g. `edge` → `beta` → `candidate` → `stable`).

The workflow will deploy a fresh Temporal stack using the specified channel (e.g. `1.31/candidate`) and run all UAT categories.

A weekly workflow (`juju-4-testing.yaml`) runs the same UATs every Monday against Juju `4.1/edge` via the team's shared `juju-testing` workflow, deploying `postgresql-k8s` from `16/stable` with `--force` since `14/stable` does not support Juju 4. Scheduled failures open or update an issue labelled `juju-4` and `bug`.

### Locally (fresh environment)

```bash
sudo -E concierge prepare -c .github/workflows/config/custom-concierge.yaml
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

Two more optional arguments set the `postgresql-k8s` channel (default `14/stable`) and whether to force-deploy it (default `false`). When forced, `postgresql-k8s` is deployed with `juju deploy --force` and imported into the Terraform state, because the Terraform provider cannot force a deployment:

```bash
just deploy-temporal 1.31 2.0 edge 16/stable true
```

### Terraform recipes

- `just apply [temporal_channel] [worker_channel] [postgresql_channel] [postgresql_force]`: apply the Terraform configuration to the existing UAT models.
- `just destroy`: destroy the Terraform-managed applications, remove the Terraform state, lock file and module cache (`terraform/.terraform`), and remove all UAT models.
- `just tf-fmt`, `just tf-validate`, `just tf-lint`: check formatting, validate the configuration and run tflint.
- `just get-system-state`: print the Juju status of each model and the Terraform state (useful after a failure).
