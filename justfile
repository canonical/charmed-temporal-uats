set export # Just variables are exported to environment variables

[private]
default:
    just --list

[private]
clean:
    rm ./worker_python/*.rock
    rm ./worker_go/*.rock

[private]
stop-local-registry:
    docker stop registry || true
    docker rm registry || true

[private]
start-local-registry:
    docker start registry || docker run -d -p 5000:5000 --name registry public.ecr.aws/docker/library/registry:2.7


[private]
push-to-local-registry rock_filepath registry tag: (start-local-registry)
    rockcraft.skopeo --insecure-policy copy --dest-tls-verify=false \
        "oci-archive:${rock_filepath}" \
        "docker://localhost:5000/${registry}:${tag}"

[private]
install-nginx-controller:
    #!/usr/bin/bash
    set -euxo pipefail

    if [ "$(kubectl get ingressclass | grep nginx | wc -l)" = "1" ]; then
        echo "nginx ingress controller already installed"
        exit 0
    fi

    kubectl apply -f https://raw.githubusercontent.com/kubernetes/ingress-nginx/refs/tags/controller-v1.13.3/deploy/static/provider/cloud/deploy.yaml

    until [[ $(kubectl -n ingress-nginx get svc | grep -E 'ingress-nginx-controller\s' | awk '{print $4}') =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] ; do
        echo "Waiting for ingress controller to be assigned an external ip"
        sleep 5
    done

[private]
cleanup-models suffix="" cleanup_all_uat_models="true":
    #!/usr/bin/bash
    set -x

    if [ "${cleanup_all_uat_models}" = "true" ]; then
        for model in $(juju models | grep "uats" | awk '{print $1}' | sed s/*//); do
            juju destroy-model --destroy-storage --no-prompt --force ${model} || true
        done
    else
        juju destroy-model --destroy-storage --no-prompt --force temporal-server-uats-${suffix} || true
        juju destroy-model --destroy-storage --no-prompt --force temporal-workers-uats-${suffix} || true
        juju destroy-model --destroy-storage --no-prompt --force cos-uats-${suffix} || true
    fi

[private]
create-models suffix="fixed" cleanup_all_uat_models="true":
    just cleanup-models ${suffix} ${cleanup_all_uat_models}
    just reset-terraform-state

    juju add-model temporal-server-uats-${suffix}
    juju model-config update-status-hook-interval=10s
    juju model-config automatically-retry-hooks=true

    juju add-model temporal-workers-uats-${suffix}
    juju model-config update-status-hook-interval=10s
    juju model-config automatically-retry-hooks=true

    juju add-model cos-uats-${suffix}
    juju model-config update-status-hook-interval=10s
    juju model-config automatically-retry-hooks=true

[private]
destroy-server-model:
    juju destroy-model --force --destroy-storage --no-prompt "temporal-server-uats-$(just get-model-suffix)"

[private]
destroy-workers-model:
    juju destroy-model --force --destroy-storage --no-prompt "temporal-workers-uats-$(just get-model-suffix)"

[private]
destroy-cos-model:
    juju destroy-model --force --destroy-storage --no-prompt "cos-uats-$(just get-model-suffix)"

[parallel]
[private]
destroy-all-models: destroy-server-model destroy-workers-model destroy-cos-model

# Initialize the Terraform working directory
initialize:
    #!/usr/bin/bash
    set -euxo pipefail

    if [ ! -d terraform/.terraform ]; then
        terraform -chdir=terraform init
    fi

# Every UAT run deploys into freshly created models, so any previous state is stale.
[private]
reset-terraform-state: initialize
    #!/usr/bin/bash
    set -euo pipefail

    resources="$(terraform -chdir=terraform state list 2>/dev/null || true)"
    if [ -n "${resources}" ]; then
        terraform -chdir=terraform state rm ${resources}
    fi

# Deploy the Temporal applications, workers and COS Lite into the existing UAT models with Terraform
apply temporal_channel="1.31/edge" temporal_worker_channel="2.0/edge" postgresql_channel="14/stable" postgresql_force="false": initialize
    #!/usr/bin/bash
    set -euxo pipefail

    model_suffix="$(just get-model-suffix)"
    server_model="temporal-server-uats-${model_suffix}"
    workers_model="temporal-workers-uats-${model_suffix}"
    cos_model="cos-uats-${model_suffix}"

    SERVER_MODEL_UUID=$(juju show-model ${server_model} --format=json | jq -er ".\"${server_model}\"[\"model-uuid\"]")
    WORKERS_MODEL_UUID=$(juju show-model ${workers_model} --format=json | jq -er ".\"${workers_model}\"[\"model-uuid\"]")
    COS_MODEL_UUID=$(juju show-model ${cos_model} --format=json | jq -er ".\"${cos_model}\"[\"model-uuid\"]")

    tf_vars="-var server_model_uuid=${SERVER_MODEL_UUID}"
    tf_vars+=" -var server_model_name=${server_model}"
    tf_vars+=" -var workers_model_uuid=${WORKERS_MODEL_UUID}"
    tf_vars+=" -var cos_model_uuid=${COS_MODEL_UUID}"
    tf_vars+=" -var temporal_channel=${temporal_channel}"
    tf_vars+=" -var temporal_worker_channel=${temporal_worker_channel}"
    tf_vars+=" -var postgresql_channel=${postgresql_channel}"
    # The solutions module defaults the postgresql-k8s base to ubuntu@22.04, which only 14/* supports.
    case "${postgresql_channel}" in
        14/*) tf_vars+=" -var postgresql_base=ubuntu@22.04" ;;
        *) tf_vars+=" -var postgresql_base=ubuntu@24.04" ;;
    esac
    tf_vars+=" -var worker_python_image=localhost:5000/worker-python:dev"
    tf_vars+=" -var worker_go_image=localhost:5000/worker-go:dev"

    # The Terraform provider cannot force-deploy a charm (e.g. postgresql-k8s 14 on Juju 4),
    # so deploy it with the juju CLI and import it into the module's state.
    if [ "${postgresql_force}" = "true" ]; then
        pg_address="module.charmed_temporal.module.postgresql.juju_application.k8s_postgresql"
        if ! juju status --model "${server_model}" --format=json | jq -e '.applications["postgresql-k8s"]' > /dev/null; then
            juju deploy postgresql-k8s postgresql-k8s \
                --model "${server_model}" \
                --channel "${postgresql_channel}" \
                --constraints arch=amd64 \
                --config profile=production \
                --trust \
                --force
        fi
        if ! terraform -chdir=terraform state list 2>/dev/null | grep -qx "${pg_address}"; then
            terraform -chdir=terraform import ${tf_vars} "${pg_address}" "${SERVER_MODEL_UUID}:postgresql-k8s"
        fi
    fi

    terraform -chdir=terraform apply -auto-approve ${tf_vars}

# Destroy the Terraform-managed applications and the UAT models
destroy:
    #!/usr/bin/bash
    set -euxo pipefail

    model_suffix="$(just get-model-suffix)"
    server_model="temporal-server-uats-${model_suffix}"
    workers_model="temporal-workers-uats-${model_suffix}"
    cos_model="cos-uats-${model_suffix}"

    if SERVER_MODEL_UUID=$(juju show-model ${server_model} --format=json | jq -er ".\"${server_model}\"[\"model-uuid\"]" 2>/dev/null) \
        && WORKERS_MODEL_UUID=$(juju show-model ${workers_model} --format=json | jq -er ".\"${workers_model}\"[\"model-uuid\"]" 2>/dev/null) \
        && COS_MODEL_UUID=$(juju show-model ${cos_model} --format=json | jq -er ".\"${cos_model}\"[\"model-uuid\"]" 2>/dev/null); then
        terraform -chdir=terraform destroy -auto-approve \
            -var "server_model_uuid=${SERVER_MODEL_UUID}" \
            -var "server_model_name=${server_model}" \
            -var "workers_model_uuid=${WORKERS_MODEL_UUID}" \
            -var "cos_model_uuid=${COS_MODEL_UUID}" || true
    fi

    just reset-terraform-state

    just cleanup-models "${model_suffix}" false

# TODO: remove once temporal-admin grants the migrated tables to every relation user.
# Each Temporal server app gets its own PostgreSQL user through pgbouncer (`relation_id_<id>`). Users created
# before temporal-admin migrates the schema are never granted access to the new tables, so their services fail
# with "permission denied for table schema_version". Remove every db/visibility relation that does not belong to
# the schema owner; the next `terraform apply` re-creates them with users that are granted the existing tables.
[private]
recreate-db-relations:
    #!/usr/bin/bash
    set -euxo pipefail

    model="temporal-server-uats-$(just get-model-suffix)"
    server_apps=(temporal-frontend temporal-history temporal-matching temporal-worker)

    jubilant wait \
        'jubilant.all_active(status, "temporal-admin")' \
        --model "${model}" \
        --error 'jubilant.any_error(status, "temporal-admin")' \
        --timeout 1800

    # The schema owner is the relation user that temporal-admin migrated with (owner of `schema_version`).
    # Tracing is disabled so the operator password is not printed.
    set +x
    pg_password="$(juju run postgresql-k8s/leader get-password --model "${model}" --format=json | jq -r '.[].results.password')"
    owner_relation_id() {
        kubectl exec --namespace "${model}" postgresql-k8s-0 --container postgresql -- \
            psql --tuples-only --no-align \
                "host=localhost user=operator password=${pg_password} dbname=$1" \
                --command "SELECT tableowner FROM pg_tables WHERE tablename = 'schema_version'" \
            | grep -oP 'relation_id_\K[0-9]+'
    }
    declare -A owner=(
        [db]="$(owner_relation_id temporal-k8s_db)"
        [visibility]="$(owner_relation_id temporal-k8s_visibility)"
    )
    set -x
    if [ -z "${owner[db]}" ] || [ -z "${owner[visibility]}" ]; then
        echo "Could not find the owners of the schema_version tables in PostgreSQL" >&2
        exit 1
    fi

    relation_id() {
        juju show-unit "$1/0" --model "${model}" --format=json \
            | jq -r --arg unit "$1/0" --arg endpoint "$2" \
                '.[$unit]["relation-info"][]? | select(.endpoint == $endpoint) | ."relation-id"'
    }

    removed=()
    for app in "${server_apps[@]}"; do
        for endpoint in db visibility; do
            id="$(relation_id "${app}" "${endpoint}")"
            if [ -n "${id}" ] && [ "${id}" != "${owner[${endpoint}]}" ]; then
                juju remove-relation --model "${model}" "${app}:${endpoint}" pgbouncer:database
                removed+=("${app}:${endpoint}")
            fi
        done
    done

    deadline=$((SECONDS + 600))
    for app_endpoint in "${removed[@]}"; do
        until [ -z "$(relation_id "${app_endpoint%%:*}" "${app_endpoint##*:}")" ]; do
            if [ "${SECONDS}" -ge "${deadline}" ]; then
                echo "Timed out waiting for ${app_endpoint} to be removed" >&2
                juju status --model "${model}" --relations
                exit 1
            fi
            echo "Waiting for ${app_endpoint} to be removed"
            sleep 5
        done
    done

# TODO: remove once temporal-admin treats "no usable database connection found" as a transient error.
# Re-creating the db relations makes pgbouncer reload, and temporal-admin re-runs the schema migration on the
# resulting relation-changed events. temporal-sql-tool can then hit a dropped connection ("no usable database
# connection found") that temporal-admin classifies as a non-permission failure, leaving the unit blocked even
# though the schema is already migrated. Re-running the idempotent `setup-schema` action recovers it.
[private]
retry-setup-schema:
    #!/usr/bin/bash
    set -euxo pipefail

    model="temporal-server-uats-$(just get-model-suffix)"
    # Require the apps to stay active for ~60s so a migration re-run triggered by the re-created relations
    # is not missed while temporal-admin still reports its previous active status.
    ready='jubilant.all_active(status, "temporal-admin", "temporal-frontend", "temporal-history", "temporal-matching", "temporal-worker")'
    migration_failed='jubilant.any_blocked(status, "temporal-admin") and "migration failed" in status.apps["temporal-admin"].app_status.message'

    for attempt in 1 2 3; do
        if ! jubilant wait "${ready}" \
            --model "${model}" \
            --error "${migration_failed}" \
            --successes 30 \
            --delay 2 \
            --timeout 900; then
            echo "temporal-admin schema migration failed (attempt ${attempt}); re-running setup-schema"
            # The blocked status hides the temporal-sql-tool error, so print the unit's recent warnings and errors.
            juju debug-log --model "${model}" --include temporal-admin/0 --level WARNING --replay --no-tail | tail -n 100 || true
            # Re-running while pgbouncer reloads its backend fails immediately with the same error.
            jubilant wait 'jubilant.all_active(status, "pgbouncer", "postgresql-k8s")' \
                --model "${model}" \
                --successes 10 \
                --delay 3 \
                --timeout 600 || true
            juju run --model "${model}" temporal-admin/0 setup-schema --wait 10m \
                || juju debug-log --model "${model}" --include temporal-admin/0 --level WARNING --replay --no-tail | tail -n 100 \
                || true
            sleep 30
            continue
        fi
        exit 0
    done

    jubilant wait "${ready}" --model "${model}" --successes 30 --delay 2 --timeout 120

# Check Terraform formatting
tf-fmt:
    terraform -chdir=terraform fmt -check -recursive

# Validate the Terraform configuration
tf-validate: initialize
    terraform -chdir=terraform validate

# Lint the Terraform configuration
tf-lint:
    tflint --chdir=terraform

[private]
create-namespaces:
    #!/usr/bin/bash
    set -euxo pipefail

    model_suffix="$(just get-model-suffix)"
    juju switch "temporal-server-uats-${model_suffix}"
    jubilant wait \
        'jubilant.all_active(status, "temporal-frontend", "temporal-admin")' \
        --model "temporal-server-uats-${model_suffix}" \
        --error 'jubilant.any_error(status, "temporal-frontend", "temporal-admin")' \
        --timeout 1800
    juju run temporal-admin/0 cli args="operator namespace create --namespace worker-go-namespace --retention 3d" --wait 2m
    juju run temporal-admin/0 cli args="operator namespace create --namespace worker-python-namespace --retention 3d" --wait 2m

# Pack the python worker image
pack-worker-python debug="":
    #!/usr/bin/bash
    set -x

    debug_options=$(if [ -n "${debug}" ]; then echo "--debug"; fi)
    cd worker_python && rockcraft pack ${debug_options}

pack-worker-go debug="":
    #!/usr/bin/bash
    set -x

    debug_options=$(if [ -n "{debug}" ]; then echo "--debug"; fi)
    cd worker_go && rockcraft pack ${debug_options}

# Lint source code
lint:
    tox -e lint

# Format source code
format:
    tox -e format

# Deploy the Temporal applications for UATs
deploy-temporal temporal_track="1.31" temporal_worker_track="2.0" temporal_risk="edge" postgresql_channel="14/stable" postgresql_force="false":
    #!/usr/bin/bash
    set -euxo pipefail

    just pack-worker-python
    worker_python_rock_filepath=$(ls -d "$PWD"/worker_python/* | grep "\.rock")

    just pack-worker-go
    worker_go_rock_filepath=$(ls -d "$PWD"/worker_go/* | grep "\.rock")

    just stop-local-registry
    just push-to-local-registry ${worker_python_rock_filepath} worker-python dev
    just push-to-local-registry ${worker_go_rock_filepath} worker-go dev

    suffix=$(head /dev/urandom | tr -dc a-z0-9 | head -c 10)

    just create-models ${suffix}

    just apply "${temporal_track}/${temporal_risk}" "${temporal_worker_track}/${temporal_risk}" "${postgresql_channel}" "${postgresql_force}"

    # TODO: remove both steps once temporal-admin grants the migrated tables to every relation user.
    just recreate-db-relations
    just apply "${temporal_track}/${temporal_risk}" "${temporal_worker_track}/${temporal_risk}" "${postgresql_channel}" "${postgresql_force}"
    just retry-setup-schema

    just create-namespaces

# Get model suffix for UAT models
get-model-suffix:
    #!/usr/bin/bash
    set -euo pipefail

    model_suffixes=$(juju models | grep uats | awk '{print $1}' | sed s/*//g | rev | cut -d- -f1 | rev | sort -u)

    if [ "$(echo \"${model_suffixes} | wc -l)" != "1" ]; then
        exit 1;
    fi

    echo "${model_suffixes}"

# Execute namespace isolation UATs
uats-namespace-isolation server_model="" workers_model="" cos_model="":
    #!/usr/bin/bash
    set -euxo pipefail

    goss validate --retry-timeout=900s --sleep 60s --color

    model_suffix=$(just get-model-suffix)

    tox -e uats-namespace-isolation -- \
        --server-model="${server_model:-temporal-server-uats-${model_suffix}}" \
        --workers-model="${workers_model:-temporal-workers-uats-${model_suffix}}" \
        --cos-model="${cos_model:-cos-uats-${model_suffix}}"

uats-ingress server_model="" workers_model="" cos_model="":
    #!/usr/bin/bash
    set -euxo pipefail

    goss validate --retry-timeout=900s --sleep 60s --color

    model_suffix=$(just get-model-suffix)

    tox -e uats-ingress -- \
        --server-model="${server_model:-temporal-server-uats-${model_suffix}}" \
        --workers-model="${workers_model:-temporal-workers-uats-${model_suffix}}" \
        --cos-model="${cos_model:-cos-uats-${model_suffix}}"

uats-cos server_model="" workers_model="" cos_model="":
    #!/usr/bin/bash
    set -euxo pipefail

    model_suffix=$(just get-model-suffix)

    juju run --model "temporal-server-uats-${model_suffix}" temporal-admin/0 \
        cli \
        args='workflow start --namespace worker-python-namespace --task-queue worker-python-queue --type HelloWorldWorkflow --input "test-cos"' --wait 1m

    # Give some time to execute workflow and for metrics to flow to COS
    sleep 60

    # goss accepts a single --gossfile value; passing it twice silently runs
    # only the last file. Validate the base deployment and COS checks separately.
    goss --gossfile goss.yaml validate --retry-timeout=1200s --sleep 60s --color
    goss --gossfile cos.goss.yaml validate --retry-timeout=1200s --sleep 60s --color

    tox -e uats-cos -- \
        --server-model="${server_model:-temporal-server-uats-${model_suffix}}" \
        --workers-model="${workers_model:-temporal-workers-uats-${model_suffix}}" \
        --cos-model="${cos_model:-cos-uats-${model_suffix}}"

# Execute AuthN/AuthZ UATs
uats-auth server_model="" workers_model="" cos_model="":
    #!/usr/bin/bash
    set -euxo pipefail

    goss validate --retry-timeout=900s --sleep 60s --color

    model_suffix=$(just get-model-suffix)

    tox -e uats-auth -- \
        --server-model="${server_model:-temporal-server-uats-${model_suffix}}" \
        --workers-model="${workers_model:-temporal-workers-uats-${model_suffix}}" \
        --cos-model="${cos_model:-cos-uats-${model_suffix}}"

# Execute all UATs
uats server_model="" workers_model="" cos_model="":
    just uats-namespace-isolation ${server_model} ${workers_model} ${cos_model}
    just uats-ingress ${server_model} ${workers_model} ${cos_model}
    just uats-cos ${server_model} ${workers_model} ${cos_model}
    # Auth UATs run last: they enable auth-enabled on the shared deployment and
    # restore it in teardown.
    just uats-auth ${server_model} ${workers_model} ${cos_model}

get-system-state:
    #!/usr/bin/bash

    df -h
    echo "---"

    model_suffix=$(just get-model-suffix)

    juju status --model "temporal-server-uats-${model_suffix}" --color --relations --storage
    echo "---"

    juju status --model "temporal-workers-uats-${model_suffix}" --color --relations --storage
    echo "---"

    juju status --model "cos-uats-${model_suffix}" --color --relations --storage
    echo "---"

    sudo k8s status
    echo "---"

    terraform -chdir=terraform state list || true
    echo "---"
