# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""UAT: AuthN and AuthZ on a deployed Charmed Temporal.

Validates the documented Google-OAuth + OpenFGA setup end to end against the
deployed product:

* Authentication: the temporal-server workload verifies bearer tokens against
  a Google-tokeninfo-compatible endpoint. A fake identity provider
  (fake_idp/fake_idp.py) is installed inside the pod so the real verification
  path (HTTPS lookup, client-id/scope/expiry checks) is exercised without real
  Google credentials. The same fake is the OIDC provider for temporal-ui-k8s
  login and the workers' token exchange.
* Authorization: users, groups and namespace roles are managed through the
  charm's OpenFGA actions; privileges are asserted through real gRPC calls
  and through the UI's HTTP API.

Probe outcomes distinguish where a request was stopped: UNAUTHENTICATED means
the claim mapper rejected the credentials, DENIED means the credentials were
accepted (or absent) and the authorizer refused the operation.

State: the module fixture enables auth on the shared UAT deployment and
restores the previous configuration afterwards. Role rules are added by
TestAuthRules, used by TestUi and TestScaleOut and revoked by
TestAuthLifecycle, so those classes run in file order; every other class
arranges its own state (UI config, TLS, worker credentials) through
fixtures that undo it. OpenFGA membership is evaluated per request,
so rule changes take effect immediately.
"""

import base64
import functools
import json
import logging
import shutil
import urllib.parse

import jubilant
import pytest

from .auth_helpers import (
    ADMIN_APP,
    ALLOWED,
    APP_NAME,
    DENIED,
    FAKE_CLIENT_ID,
    FAKE_CLIENT_SECRET,
    OPENFGA_APP,
    SSC_APP,
    UI_APP,
    UNAUTHENTICATED,
    UNIT,
    WORKER_APPS,
    WORKLOAD_CA_BUNDLE,
    add_rule,
    admin_cli,
    charm_has_endpoint,
    create_authorization_model,
    fake_idp_requests,
    fake_idp_url,
    has_frontend_ca,
    has_rule,
    health_check,
    install_fake_idp,
    make_cert_dir,
    probe,
    relation_present,
    remove_cmr,
    remove_relation,
    remove_rule,
    restore_config,
    run_action,
    scale,
    start_fake_idp,
    start_workflow,
    stop_fake_idp,
    ui_address,
    ui_call,
    ui_oidc_authorize,
    ui_oidc_login,
    undo_worker_tls,
    uninstall_fake_idp,
    unit_frontend,
    wait_active,
    wait_for_plan,
    wait_server_applied,
    wait_serving,
    wait_until,
    workflow_result,
)
from .conftest import GO_NAMESPACE, GO_TASK_QUEUE, PYTHON_NAMESPACE, PYTHON_TASK_QUEUE

logger = logging.getLogger(__name__)

# Identities known to the fake IdP's tokeninfo endpoint (fake_idp/fake_idp.py).
# Admin groups are configured as a comma-separated list; users of both the
# first and the last entry are exercised.
OPS_GROUP = "uat-ops"
ADMIN_GROUP = "uat-admins"
ADMIN_USER = "admin@example.com"
ADMIN_TOKEN = "fake-admin"
ADMIN_UNCACHED_TOKEN = "fake-admin-uncached"
OPS_USER = "ops@example.com"
OPS_TOKEN = "fake-ops"
WRITER_USER = "writer@example.com"
WRITER_TOKEN = "fake-writer"
WRITER_GROUP = "uat-writers"
READER_USER = "reader@example.com"
READER_TOKEN = "fake-reader"
READER_GROUP = "uat-readers"
MULTI_USER = "multi@example.com"
MULTI_TOKEN = "fake-multi"
NSADMIN_USER = "nsadmin@example.com"
NSADMIN_TOKEN = "fake-nsadmin"
NSADMIN_GROUP = "uat-ns-admins"
SA_USER = "sa@proj.iam.gserviceaccount.com"
SA_TOKEN = "fake-service-account"
NOGROUP_USER = "nogroup@example.com"
NOGROUP_TOKEN = "fake-nogroup"
INVALID_TOKEN = "not-a-real-token"
OPEN_NS = "open-ns"

AUTH_CONFIG = {
    "auth-enabled": "true",
    "auth-google-client-id": FAKE_CLIENT_ID,
    "auth-admin-groups": f"{OPS_GROUP},{ADMIN_GROUP}",
    "auth-open-access-namespaces": OPEN_NS,
}

# Role rules (check/add/remove-auth-rule parameters): user -> group
# memberships and group -> (namespace, role) grants. Added by
# test_add_rules_grants_access, revoked by test_remove_rules_revokes_access.
MEMBERSHIPS = [
    {"user": WRITER_USER, "group": WRITER_GROUP},
    {"user": SA_USER, "group": WRITER_GROUP},
    {"user": READER_USER, "group": READER_GROUP},
    {"user": MULTI_USER, "group": READER_GROUP},
    {"user": MULTI_USER, "group": WRITER_GROUP},
    {"user": NSADMIN_USER, "group": NSADMIN_GROUP},
    {"user": OPS_USER, "group": OPS_GROUP},
]
GRANTS = [
    {"group": WRITER_GROUP, "namespace": PYTHON_NAMESPACE, "role": "writer"},
    {"group": READER_GROUP, "namespace": PYTHON_NAMESPACE, "role": "reader"},
    {"group": NSADMIN_GROUP, "namespace": PYTHON_NAMESPACE, "role": "admin"},
]

# The identity the workers' OIDC credential maps to (its own, so worker access
# depends only on these rules), granted writer on both worker namespaces.
WORKER_SA = "worker@proj.iam.gserviceaccount.com"
WORKER_GROUP = "uat-workers"
WORKER_GO_GRANT = {"group": WORKER_GROUP, "namespace": GO_NAMESPACE, "role": "writer"}
WORKER_RULES = [
    {"user": WORKER_SA, "group": WORKER_GROUP},
    {"group": WORKER_GROUP, "namespace": PYTHON_NAMESPACE, "role": "writer"},
    WORKER_GO_GRANT,
]

# Expected outcome for a member of any auth-admin-groups entry: system admin,
# full access in every namespace plus cluster operations.
SYSTEM_ADMIN_ACCESS = {
    (GO_NAMESPACE, "list"): ALLOWED,
    (GO_NAMESPACE, "start"): ALLOWED,
    (GO_NAMESPACE, "update_namespace"): ALLOWED,
    ("default", "list_namespaces"): ALLOWED,
    ("default", "register_namespace"): ALLOWED,
}

# (namespace, workflow type, task queue, result suffix) per deployed worker.
WORKER_CASES = (
    pytest.param(PYTHON_NAMESPACE, "HelloWorldWorkflow", PYTHON_TASK_QUEUE, "python", id="python"),
    pytest.param(GO_NAMESPACE, "Workflow", GO_TASK_QUEUE, "go", id="go"),
)

pytestmark = pytest.mark.usefixtures("auth_enabled")


@pytest.fixture(scope="module")
def fake_certs():
    """Fake IdP CA, server certificate and signing keys shared by all units."""
    directory = make_cert_dir()
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture(scope="module")
def auth_enabled(juju_server_model: jubilant.Juju, juju_workers_model: jubilant.Juju, fake_certs):
    """Enable OpenFGA-backed auth on the deployed temporal-k8s, then restore the previous config."""
    juju = juju_server_model

    deployed_openfga = OPENFGA_APP not in juju.status().apps
    if deployed_openfga:
        juju.deploy(OPENFGA_APP, channel="2.0/stable", trust=True)
    added_database_relation = not relation_present(juju, f"{OPENFGA_APP}:database")
    if added_database_relation:
        juju.integrate(f"{OPENFGA_APP}:database", "postgresql-k8s:database")
    juju.wait(
        lambda s: jubilant.all_active(s, OPENFGA_APP) and jubilant.all_agents_idle(s, OPENFGA_APP),
        successes=3,
        timeout=1200,
    )

    current = juju.config(APP_NAME)
    original = {key: current.get(key) for key in AUTH_CONFIG}
    juju.config(APP_NAME, AUTH_CONFIG)
    # From here on the shared deployment is modified: a failed setup must
    # restore it as well, or the next UAT suite runs against auth.
    added_openfga_relation = False
    try:
        added_openfga_relation = not relation_present(juju, f"{APP_NAME}:openfga")
        if added_openfga_relation:
            juju.integrate(f"{APP_NAME}:openfga", f"{OPENFGA_APP}:openfga")

        # The server stays blocked ("missing openfga authorization model") until
        # the model is created via the charm action. Both messages only appear
        # once the config change was handled, unlike a (stale) plain "active".
        model_missing = "missing openfga authorization model"
        status = juju.wait(
            lambda s: (
                jubilant.all_agents_idle(s, APP_NAME)
                and s.apps[APP_NAME].app_status.message in ("auth enabled", model_missing)
            ),
            successes=3,
            error=jubilant.any_error,
            timeout=900,
        )
        if status.apps[APP_NAME].app_status.message == model_missing:
            create_authorization_model(juju)
        wait_server_applied(juju, present=("AUTH_ENABLED",))
        message = juju.status().apps[APP_NAME].units[UNIT].workload_status.message
        assert message == "auth enabled", f"unexpected workload message: {message}"

        # Clean slate: an interrupted earlier run may have left tuples behind,
        # and the tests assume no user rules exist when they start.
        for rule in [*MEMBERSHIPS, *GRANTS, *WORKER_RULES]:
            remove_rule(juju, **rule)
        # Admin membership for the whole module: the temporal-admin-k8s cli
        # action and the setup/assertions below run with --api-key=fake-admin.
        add_rule(juju, user=ADMIN_USER, group=ADMIN_GROUP)

        install_fake_idp(juju, UNIT, fake_certs)
        assert probe(unit_frontend(juju), "default", "list_namespaces", token=ADMIN_TOKEN) == (
            ALLOWED
        )

        # The open-access namespace must exist for the open-access tests.
        args = f"--api-key={ADMIN_TOKEN} --tls=false operator namespace"
        if admin_cli(juju, f"{args} describe --namespace {OPEN_NS}").status != "completed":
            create = admin_cli(juju, f"{args} create --namespace {OPEN_NS} --retention 3d")
            assert create.status == "completed", create.results

        yield juju
    finally:
        logger.info("removing the fake IdP and restoring the auth configuration")
        try:
            remove_rule(juju, user=ADMIN_USER, group=ADMIN_GROUP)
            uninstall_fake_idp(juju, UNIT)
        finally:
            restore_config(juju, APP_NAME, original)
            if original["auth-enabled"]:
                wait_active(juju)
            else:
                wait_server_applied(juju, absent=("AUTH_ENABLED",))
            wait_active(juju_workers_model, *WORKER_APPS, timeout=600)
            if added_openfga_relation:
                remove_relation(juju, f"{APP_NAME}:openfga", f"{OPENFGA_APP}:openfga")
            if added_database_relation and not deployed_openfga:
                remove_relation(juju, f"{OPENFGA_APP}:database", "postgresql-k8s:database")
            if deployed_openfga and OPENFGA_APP in juju.status().apps:
                juju.remove_application(OPENFGA_APP)
                juju.wait(lambda s: OPENFGA_APP not in s.apps, timeout=600)


@pytest.fixture(scope="module")
def worker_auth(auth_enabled, juju_workers_model: jubilant.Juju, fake_certs):
    """Configure both deployed workers for Google OIDC and grant their SA writer access.

    Uses the recommended auth-secret-id path: a juju secret holding the OIDC
    parameters, granted to and referenced by both workers. The charm injects
    it as TEMPORAL_OIDC_* env vars; oidc-token-uri points at the fake exchange
    on the temporal unit. Restores the workers and removes the rules afterwards.
    """
    server, workers = auth_enabled, juju_workers_model
    content = {
        "auth-provider": "google",
        "oidc-auth-type": "service_account",
        "oidc-project-id": "fake-project",
        "oidc-private-key-id": "fake-key-id",
        "oidc-private-key": (fake_certs / "sa.key").read_text(),
        "oidc-client-email": WORKER_SA,
        "oidc-client-id": "1234567890",
        "oidc-auth-uri": "https://accounts.google.com/o/oauth2/auth",
        "oidc-token-uri": f"{fake_idp_url(server)}/token",
        "oidc-auth-cert-url": "https://www.googleapis.com/oauth2/v1/certs",
        "oidc-client-cert-url": (
            "https://www.googleapis.com/robot/v1/metadata/x509/" + urllib.parse.quote(WORKER_SA)
        ),
    }
    secret = None
    originals = {}
    try:
        # Grants first: a worker restarted with credentials but no grants crash-loops.
        for rule in WORKER_RULES:
            add_rule(server, **rule)
        for stale in [s for s in workers.secrets() if s.name == "worker-auth"]:
            workers.remove_secret(stale.uri)
        secret = workers.add_secret("worker-auth", content, info="worker OIDC credentials")
        live_secrets = {str(s.uri) for s in workers.secrets()}
        for app in WORKER_APPS:
            workers.grant_secret(secret, app)
            # An auth-secret-id left by an aborted run points at a deleted
            # secret; restoring it would fail the config-changed hook.
            original = workers.config(app).get("auth-secret-id")
            originals[app] = original if original in live_secrets else None
            workers.config(app, {"auth-secret-id": str(secret)})
        # The secret's content reached each workload: provider, identity and
        # token exchange (the key itself is required but unused by the test
        # workers, which fetch their token from the fake exchange unsigned).
        injected = (
            "TEMPORAL_AUTH_PROVIDER: google",
            f"TEMPORAL_OIDC_CLIENT_EMAIL: {WORKER_SA}",
            "TEMPORAL_OIDC_PRIVATE_KEY_ID: fake-key-id",
            f"TEMPORAL_OIDC_TOKEN_URI: {content['oidc-token-uri']}",
        )
        for app in WORKER_APPS:
            wait_for_plan(workers, f"{app}/0", present=injected)
        tls_frontend = relation_present(server, f"{APP_NAME}:frontend-certificates")
        workers.wait(
            lambda s: (
                jubilant.all_agents_idle(s, *WORKER_APPS)
                and (tls_frontend or jubilant.all_active(s, *WORKER_APPS))
            ),
            successes=3,
            error=jubilant.any_error,
            timeout=900,
        )
        yield
    finally:
        for app, original in originals.items():
            if original:
                workers.config(app, {"auth-secret-id": original})
            else:
                workers.config(app, reset=["auth-secret-id"])
        # The charm resolves auth-secret-id in the queued config-changed hook:
        # removing the secret before it ran fails it with SecretNotFoundError.
        # No active-wait: auth is still on, so anonymous workers are blocked
        # until auth_enabled's teardown disables it. A failed wait leaves the
        # secret and rules behind; the next run's setup sweeps both.
        for app, original in originals.items():
            if not original:
                wait_for_plan(workers, f"{app}/0", absent=("TEMPORAL_AUTH_PROVIDER: google",))
        workers.wait(
            lambda s: jubilant.all_agents_idle(s, *WORKER_APPS),
            error=jubilant.any_error,
            timeout=600,
        )
        if secret is not None:
            workers.remove_secret(secret)
        for rule in WORKER_RULES:
            remove_rule(server, **rule)


@pytest.fixture
def frontend(juju_server_model: jubilant.Juju) -> str:
    """gRPC address of the first temporal-k8s unit's frontend."""
    return unit_frontend(juju_server_model)


class TestAuthBasics:
    """Baseline hardening: CA bundle, anonymous health probe, credential validation."""

    def test_workload_has_ca_bundle(self, juju_server_model: jubilant.Juju):
        """The rock ships a CA bundle so the server can verify googleapis.com over TLS."""
        out = juju_server_model.ssh(
            UNIT,
            f"test -s {WORKLOAD_CA_BUNDLE} && echo present || echo missing",
            container="temporal",
        )
        assert out.strip() == "present", (
            f"{WORKLOAD_CA_BUNDLE} missing from the temporal-server image"
        )

    def test_health_check_allowed_anonymously(self, frontend):
        """The gRPC health check and GetSystemInfo stay reachable without credentials.

        Load balancers and probes call them anonymously; the authorizer exempts
        them like upstream's default authorizer does.
        """
        assert health_check(frontend) is True

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="upstream: internal-frontend (7236) maps every caller to a system admin",
    )
    def test_internal_frontend_requires_auth(self, juju_server_model: jubilant.Juju):
        """internal-frontend (7236) should refuse anonymous callers like the frontend does.

        Upstream maps every internal-frontend caller to a system admin, so it
        must be protected at the network or TLS layer instead. The charm's own
        pebble alive-check depends on it staying reachable (it runs
        `operator cluster health` against 7236). Strict xfail keeps the
        limitation visible.
        """
        target = unit_frontend(juju_server_model, port=7236)
        assert probe(target, GO_NAMESPACE, "list") == DENIED

    @pytest.mark.parametrize(
        "token,header",
        [
            pytest.param(INVALID_TOKEN, None, id="unknown-token"),
            pytest.param("fake-expired", None, id="expired-token"),
            pytest.param("fake-unverified", None, id="unverified-email"),
            pytest.param("fake-wrong-client", None, id="wrong-client-id"),
            pytest.param("fake-no-scope", None, id="missing-email-scope"),
            pytest.param("fake-bad-exp", None, id="malformed-expiry"),
            pytest.param("fake-sa-unverified", None, id="service-account-unverified-email"),
            pytest.param("fake-sa-no-scope", None, id="service-account-missing-email-scope"),
            pytest.param(None, WRITER_TOKEN, id="header-without-bearer"),
            pytest.param(None, f"Basic {WRITER_TOKEN}", id="non-bearer-scheme"),
            pytest.param(None, "Bearer ", id="empty-bearer-token"),
        ],
    )
    def test_invalid_credentials_denied(self, frontend, token, header):
        """Malformed, expired, unverified or mis-issued credentials are rejected (AuthN).

        The rejection happens in the claim mapper, before authorization, so even
        an open-access namespace (writable by any authenticated user) is refused.
        """
        for namespace in (PYTHON_NAMESPACE, OPEN_NS):
            assert probe(frontend, namespace, "list", token=token, header=header) == (
                UNAUTHENTICATED
            )

    def test_valid_token_without_rules_denied(self, juju_server_model: jubilant.Juju, frontend):
        """A verified user with no OpenFGA grants is authenticated but not authorized."""
        assert not has_rule(juju_server_model, **MEMBERSHIPS[0])
        assert not has_rule(juju_server_model, **GRANTS[0])
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=WRITER_TOKEN) == DENIED
        assert probe(frontend, PYTHON_NAMESPACE, "start", token=WRITER_TOKEN) == DENIED


class TestAuthRules:
    """OpenFGA rule lifecycle: add, inspect, validate, role enforcement, token verification."""

    @pytest.mark.dependency()
    def test_add_rules_grants_access(self, juju_server_model: jubilant.Juju, frontend):
        """Adding users to groups and groups to namespaces grants the roles."""
        for rule in [*MEMBERSHIPS, *GRANTS]:
            add_rule(juju_server_model, **rule)
        # The full per-role matrices are asserted in test_role_access; this only
        # proves end to end that the rules just added took effect.
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=WRITER_TOKEN) == ALLOWED
        assert probe(frontend, PYTHON_NAMESPACE, "start", token=WRITER_TOKEN) == ALLOWED

    def test_rule_inspection_actions(self, juju_server_model: jubilant.Juju):
        """list-auth-rule, list-system-admins and check-auth-rule report the stored rules."""
        juju = juju_server_model
        task = run_action(juju, UNIT, "list-auth-rule", user=READER_USER)
        assert task.status == "completed", task.results
        assert f"group:{READER_GROUP}" in task.results["output"]["member"], task.results
        assert f"namespace:{PYTHON_NAMESPACE}" in task.results["output"]["reader"], task.results

        task = run_action(juju, UNIT, "list-auth-rule", namespace=PYTHON_NAMESPACE)
        assert task.status == "completed", task.results
        for grant in GRANTS:
            assert f"group:{grant['group']}" in task.results["output"][grant["role"]], task.results

        task = run_action(juju, UNIT, "list-system-admins")
        assert task.status == "completed", task.results
        assert ADMIN_USER in str(task.results["output"]), task.results
        assert OPS_USER in str(task.results["output"]), task.results

        # check-auth-rule on a user resolves the model's role hierarchy
        # (writer implies reader), unlike the direct group grants.
        assert has_rule(juju, user=WRITER_USER, namespace=PYTHON_NAMESPACE, role="reader")
        assert not has_rule(juju, user=READER_USER, namespace=PYTHON_NAMESPACE, role="writer")

    @pytest.mark.parametrize(
        "params,error",
        [
            pytest.param(
                {"group": WRITER_GROUP, "namespace": PYTHON_NAMESPACE, "role": "owner"},
                "not in allowed roles",
                id="unknown-role",
            ),
            pytest.param({"user": WRITER_USER}, "combination not supported", id="user-only"),
            pytest.param(
                {"user": WRITER_USER, "group": WRITER_GROUP, "namespace": PYTHON_NAMESPACE},
                "combination not supported",
                id="mixed-combination",
            ),
        ],
    )
    def test_invalid_rule_parameters_rejected(
        self, juju_server_model: jubilant.Juju, params, error
    ):
        """add-auth-rule refuses unknown roles and unsupported parameter combinations."""
        task = run_action(juju_server_model, UNIT, "add-auth-rule", **params)
        assert task.status == "failed" and error in task.message, task.message

    @pytest.mark.parametrize(
        "token,expected",
        [
            # An anonymous caller (no credentials) gets denied on every operation
            # the same outcome whether or not any rules exist.
            pytest.param(
                None,
                {
                    (PYTHON_NAMESPACE, "list"): DENIED,
                    (PYTHON_NAMESPACE, "start"): DENIED,
                    (PYTHON_NAMESPACE, "poll_workflow_task"): DENIED,
                    (PYTHON_NAMESPACE, "update_namespace"): DENIED,
                    ("default", "register_namespace"): DENIED,
                    ("default", "list_namespaces"): DENIED,
                },
                id="anonymous",
            ),
            # uat-writers is a writer on the python namespace: write access there
            # (including polling tasks like a worker), nothing on other
            # namespaces, and no admin operations, namespace administration
            # needs the admin role, and creating a namespace needs admin on the
            # new name, which only system admins have.
            pytest.param(
                WRITER_TOKEN,
                {
                    (PYTHON_NAMESPACE, "list"): ALLOWED,
                    (PYTHON_NAMESPACE, "start"): ALLOWED,
                    (PYTHON_NAMESPACE, "poll_workflow_task"): ALLOWED,
                    (GO_NAMESPACE, "list"): DENIED,
                    (GO_NAMESPACE, "start"): DENIED,
                    (PYTHON_NAMESPACE, "update_namespace"): DENIED,
                    ("default", "register_namespace"): DENIED,
                },
                id="writer",
            ),
            # uat-readers is a reader: read-only on its own namespace, it cannot
            # poll tasks, i.e. act as a worker; any namespace role also implies
            # cluster-wide read (e.g. ListNamespaces).
            pytest.param(
                READER_TOKEN,
                {
                    (PYTHON_NAMESPACE, "list"): ALLOWED,
                    (PYTHON_NAMESPACE, "start"): DENIED,
                    (PYTHON_NAMESPACE, "poll_workflow_task"): DENIED,
                    (PYTHON_NAMESPACE, "update_namespace"): DENIED,
                    (GO_NAMESPACE, "list"): DENIED,
                    ("default", "list_namespaces"): ALLOWED,
                },
                id="reader",
            ),
            # Member of both the reader and the writer groups on the same
            # namespace: the highest role wins.
            pytest.param(
                MULTI_TOKEN,
                {
                    (PYTHON_NAMESPACE, "list"): ALLOWED,
                    (PYTHON_NAMESPACE, "start"): ALLOWED,
                    (PYTHON_NAMESPACE, "update_namespace"): DENIED,
                },
                id="multi-group-highest-role-wins",
            ),
            # uat-ns-admins is a namespace admin: full control of its own
            # namespace only, no other namespace and no new namespaces.
            pytest.param(
                NSADMIN_TOKEN,
                {
                    (PYTHON_NAMESPACE, "list"): ALLOWED,
                    (PYTHON_NAMESPACE, "start"): ALLOWED,
                    (PYTHON_NAMESPACE, "update_namespace"): ALLOWED,
                    (GO_NAMESPACE, "list"): DENIED,
                    (GO_NAMESPACE, "update_namespace"): DENIED,
                    ("default", "register_namespace"): DENIED,
                },
                id="namespace-admin",
            ),
            # A Google service account (azp != the configured client id, which is
            # allowed for *.iam.gserviceaccount.com identities) is a plain writer
            # on the namespace.
            pytest.param(
                SA_TOKEN,
                {
                    (PYTHON_NAMESPACE, "list"): ALLOWED,
                    (PYTHON_NAMESPACE, "start"): ALLOWED,
                    (GO_NAMESPACE, "list"): DENIED,
                    (PYTHON_NAMESPACE, "update_namespace"): DENIED,
                },
                id="service-account-bypasses-client-id",
            ),
            # Members of the first and last auth-admin-groups entries are both
            # system admins.
            pytest.param(OPS_TOKEN, SYSTEM_ADMIN_ACCESS, id="admin-group-first-entry"),
            pytest.param(ADMIN_TOKEN, SYSTEM_ADMIN_ACCESS, id="admin-group-last-entry"),
        ],
    )
    def test_role_access(self, frontend, token, expected):
        """Anonymous callers and namespace role grants map to per-operation outcomes."""
        for (namespace, operation), outcome in expected.items():
            result = probe(frontend, namespace, operation, token=token)
            assert result == outcome, (
                f"{operation} on {namespace}: expected {outcome}, got {result}"
            )

    def test_reader_cannot_modify_existing_workflow(self, frontend):
        """A reader can inspect a writer's workflow but cannot signal or terminate it."""
        workflow_id = start_workflow(frontend, PYTHON_NAMESPACE, WRITER_TOKEN)

        def outcome(operation, token):
            return probe(
                frontend, PYTHON_NAMESPACE, operation, token=token, workflow_id=workflow_id
            )

        assert outcome("describe_workflow", READER_TOKEN) == ALLOWED
        assert outcome("signal_workflow", READER_TOKEN) == DENIED
        assert outcome("terminate_workflow", READER_TOKEN) == DENIED
        assert outcome("signal_workflow", WRITER_TOKEN) == ALLOWED
        assert outcome("terminate_workflow", WRITER_TOKEN) == ALLOWED

    def test_tokeninfo_endpoint_consulted(self, juju_server_model: jubilant.Juju, frontend):
        """A rejected token was looked up over HTTPS at the (fake) Google tokeninfo endpoint.

        Rejections are never cached, so the lookup happens on every request:
        proof that the claim mapper really performs remote verification rather
        than rejecting locally.
        """
        before = len(fake_idp_requests(juju_server_model, UNIT))
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=INVALID_TOKEN) == UNAUTHENTICATED
        lookups = fake_idp_requests(juju_server_model, UNIT)[before:]
        assert any('"GET /oauth2/v3/tokeninfo HTTP/1.1" 400' in line for line in lookups), lookups

    def test_tokeninfo_outage_fails_closed(self, juju_server_model: jubilant.Juju, frontend):
        """An unreachable tokeninfo endpoint rejects new tokens and the rejection is not cached.

        A token verified moments before the outage keeps working from the
        server's short-lived token cache.
        """
        juju = juju_server_model
        assert probe(frontend, GO_NAMESPACE, "list", token=ADMIN_TOKEN) == ALLOWED
        stop_fake_idp(juju, UNIT)
        try:
            assert probe(frontend, GO_NAMESPACE, "list", token=ADMIN_UNCACHED_TOKEN) == (
                UNAUTHENTICATED
            )
            assert probe(frontend, GO_NAMESPACE, "list", token=ADMIN_TOKEN) == ALLOWED
        finally:
            start_fake_idp(juju, UNIT)
        before = len(fake_idp_requests(juju, UNIT))
        assert probe(frontend, GO_NAMESPACE, "list", token=ADMIN_UNCACHED_TOKEN) == ALLOWED
        lookups = fake_idp_requests(juju, UNIT)[before:]
        assert any('"GET /oauth2/v3/tokeninfo HTTP/1.1" 200' in line for line in lookups), lookups


@pytest.mark.dependency(depends=["TestAuthRules::test_add_rules_grants_access"])
class TestAdminCli:
    """temporal-admin-k8s cli action under auth."""

    def test_admin_cli_requires_api_key(self, juju_server_model: jubilant.Juju):
        """The temporal-admin-k8s cli action is subject to auth and works with --api-key."""
        # The UAT deployment only creates the worker namespaces (no "default").
        args = f"operator namespace describe --namespace {GO_NAMESPACE}"
        for credentials in ("", f"--api-key={INVALID_TOKEN} --tls=false "):
            task = admin_cli(juju_server_model, f"{credentials}{args}")
            assert task.status == "failed" and "Request unauthorized" in task.message, task.results

        # The temporal CLI implies TLS when --api-key is set; this frontend is plaintext.
        task = admin_cli(juju_server_model, f"--api-key={ADMIN_TOKEN} --tls=false {args}")
        assert task.status == "completed", task.results
        # A valid token whose user cannot read the target namespace is refused too.
        task = admin_cli(juju_server_model, f"--api-key={WRITER_TOKEN} --tls=false {args}")
        assert task.status == "failed", task.results
        # The action is not admin-gated: the same token can list workflows in
        # the namespace where its user has write (hence read) access.
        task = admin_cli(
            juju_server_model,
            f"--api-key={WRITER_TOKEN} --tls=false workflow list --namespace {PYTHON_NAMESPACE}",
        )
        assert task.status == "completed", task.results


class TestNamespaces:
    """Namespace-level authorization boundaries."""

    def test_open_access_namespace(self, frontend):
        """Open-access namespaces are writable by any authenticated user, never anonymously."""
        assert probe(frontend, OPEN_NS, "start", token=NOGROUP_TOKEN) == ALLOWED
        assert probe(frontend, OPEN_NS, "list", token=NOGROUP_TOKEN) == ALLOWED
        # Open access grants writer, not admin.
        assert probe(frontend, OPEN_NS, "update_namespace", token=NOGROUP_TOKEN) == DENIED
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=NOGROUP_TOKEN) == DENIED
        assert probe(frontend, OPEN_NS, "list") == DENIED
        assert probe(frontend, OPEN_NS, "start") == DENIED


@pytest.fixture(scope="class")
def ui_oidc(auth_enabled):
    """Turn on UI OIDC login against the fake IdP for one class, then restore the UI config.

    The UI client id is the server's auth-google-client-id, as in a real
    Google deployment: the server only accepts access tokens issued to it.
    """
    juju = auth_enabled
    issuer = fake_idp_url(juju)
    config = {
        "auth-enabled": "true",
        "auth-provider-url": issuer,
        "auth-client-id": FAKE_CLIENT_ID,
        "auth-client-secret": FAKE_CLIENT_SECRET,
    }
    current = juju.config(UI_APP)
    original = {key: current.get(key) for key in config}

    def ui_message(message):
        return lambda s: (
            s.apps[UI_APP].units[f"{UI_APP}/0"].workload_status.message == message
            and jubilant.all_active(s, UI_APP)
            and jubilant.all_agents_idle(s, UI_APP)
        )

    def ui_broken(s):
        return jubilant.any_error(s) or jubilant.any_blocked(s, UI_APP)

    juju.config(UI_APP, config)
    try:
        # "auth enabled" is reported only once ui-server is up, i.e. after it
        # fetched the IdP discovery document (it exits otherwise).
        juju.wait(ui_message("auth enabled"), error=ui_broken, timeout=600)
        yield ui_address(juju), issuer
    finally:
        restore_config(juju, UI_APP, original)
        juju.wait(ui_message(""), error=ui_broken, timeout=600)


def ui_operation_status(frontend, base, namespace, operation, token=None, id_token=None) -> int:
    """Call a UI operation and return the HTTP status.

    "terminate" targets a fresh workflow started by the admin, so the caller's
    own rights are the only thing that decides the outcome.
    """
    workflow_id = None
    if operation == "terminate":
        workflow_id = start_workflow(frontend, namespace, ADMIN_TOKEN)
    return ui_call(base, namespace, operation, token, id_token, workflow_id)


@pytest.mark.dependency(depends=["TestAuthRules::test_add_rules_grants_access"])
class TestUi:
    """temporal-ui-k8s under server-side auth, through the UI's HTTP API.

    The UI is a credential proxy: it forwards the caller's bearer token to the
    frontend and is never a privileged client itself, it must not become a
    way around server auth (e.g. by holding its own credentials or reaching
    the internal-frontend, which treats every caller as a system admin).
    Every role is checked for a read (list workflows) and a write (terminate
    a workflow), both where it is allowed and where it is not. With UI OIDC
    on (ui_oidc), the login is replayed without a browser against the fake IdP
    and the resulting session must carry exactly the logged-in user's rights.
    Uses the role rules added by TestAuthRules.
    """

    @pytest.mark.parametrize(
        "token,namespace,operation,expected",
        [
            pytest.param(None, PYTHON_NAMESPACE, "list", 403, id="anonymous-read"),
            pytest.param(None, PYTHON_NAMESPACE, "terminate", 403, id="anonymous-write"),
            pytest.param(INVALID_TOKEN, OPEN_NS, "list", 403, id="invalid-token-read"),
            pytest.param(INVALID_TOKEN, OPEN_NS, "terminate", 403, id="invalid-token-write"),
            pytest.param(NOGROUP_TOKEN, OPEN_NS, "list", 200, id="open-access-user-read"),
            pytest.param(NOGROUP_TOKEN, OPEN_NS, "terminate", 200, id="open-access-user-write"),
            pytest.param(
                NOGROUP_TOKEN, PYTHON_NAMESPACE, "list", 403, id="open-access-user-read-other-ns"
            ),
            pytest.param(
                NOGROUP_TOKEN,
                PYTHON_NAMESPACE,
                "terminate",
                403,
                id="open-access-user-write-other-ns",
            ),
            pytest.param(READER_TOKEN, PYTHON_NAMESPACE, "list", 200, id="reader-read"),
            pytest.param(READER_TOKEN, PYTHON_NAMESPACE, "terminate", 403, id="reader-write"),
            pytest.param(READER_TOKEN, GO_NAMESPACE, "list", 403, id="reader-read-other-ns"),
            pytest.param(WRITER_TOKEN, PYTHON_NAMESPACE, "list", 200, id="writer-read"),
            pytest.param(WRITER_TOKEN, PYTHON_NAMESPACE, "terminate", 200, id="writer-write"),
            pytest.param(WRITER_TOKEN, GO_NAMESPACE, "terminate", 403, id="writer-write-other-ns"),
            pytest.param(ADMIN_TOKEN, GO_NAMESPACE, "list", 200, id="system-admin-read"),
            pytest.param(ADMIN_TOKEN, GO_NAMESPACE, "terminate", 200, id="system-admin-write"),
        ],
    )
    def test_api_is_not_an_auth_bypass(
        self, juju_server_model: jubilant.Juju, frontend, token, namespace, operation, expected
    ):
        """Without UI login, the UI API carries exactly the caller's own privileges.

        Allowed calls return 200; anonymous, invalid and under-privileged
        callers get the frontend's PermissionDenied (403).
        """
        base = ui_address(juju_server_model)
        assert ui_operation_status(frontend, base, namespace, operation, token) == expected

    def test_login_redirects_to_configured_idp(self, juju_server_model: jubilant.Juju, ui_oidc):
        """/auth/sso starts an authorization-code flow with the charm's OIDC config."""
        base, issuer = ui_oidc
        _, request, _ = ui_oidc_authorize(base, ADMIN_TOKEN)
        hostname = juju_server_model.config(UI_APP)["external-hostname"]
        assert request["endpoint"] == f"{issuer}/authorize", request
        assert request["client_id"] == FAKE_CLIENT_ID, request
        assert request["redirect_uri"] == f"https://{hostname}/auth/sso/callback", request
        assert request["response_type"] == "code", request
        assert {"openid", "email"} <= set(request["scope"].split()), request
        assert request["state"] and request["nonce"], request

    @pytest.mark.parametrize(
        "login,email,namespace,operation,expected",
        [
            pytest.param(
                ADMIN_TOKEN, ADMIN_USER, GO_NAMESPACE, "terminate", 200, id="system-admin-write"
            ),
            pytest.param(
                NOGROUP_TOKEN, NOGROUP_USER, OPEN_NS, "list", 200, id="open-access-user-read"
            ),
            pytest.param(
                NOGROUP_TOKEN,
                NOGROUP_USER,
                PYTHON_NAMESPACE,
                "list",
                403,
                id="open-access-user-read-other-ns",
            ),
            pytest.param(
                READER_TOKEN, READER_USER, PYTHON_NAMESPACE, "list", 200, id="reader-read"
            ),
            pytest.param(
                READER_TOKEN, READER_USER, PYTHON_NAMESPACE, "terminate", 403, id="reader-write"
            ),
            pytest.param(
                WRITER_TOKEN, WRITER_USER, PYTHON_NAMESPACE, "terminate", 200, id="writer-write"
            ),
            pytest.param(
                WRITER_TOKEN,
                WRITER_USER,
                GO_NAMESPACE,
                "terminate",
                403,
                id="writer-write-other-ns",
            ),
        ],
    )
    def test_login_session_is_authorized_as_the_user(
        self, ui_oidc, frontend, login, email, namespace, operation, expected
    ):
        """A browser-less OIDC login yields a session the frontend authorizes as that user.

        The UI exchanges the code, verifies the RS256 ID token against the
        IdP's JWKS and hands the IdP access token to the browser, which sends
        it on API calls; the server verifies it through tokeninfo + OpenFGA.
        This only works when the UI client id is the server's
        auth-google-client-id.
        """
        base, _ = ui_oidc
        _, user = ui_oidc_login(base, login)
        assert user["Email"] == email, user
        status = ui_operation_status(
            frontend, base, namespace, operation, user["AccessToken"], user["IDToken"]
        )
        assert status == expected

    def test_forged_or_missing_session_rejected(self, ui_oidc):
        """With UI login on, the UI refuses missing sessions, forged ID tokens and forged state."""
        base, _ = ui_oidc
        _, user = ui_oidc_login(base, NOGROUP_TOKEN)
        assert ui_call(base, OPEN_NS, "list", user["AccessToken"], user["IDToken"]) == 200
        # No credentials: refused by the UI itself (401), not by the frontend (403).
        assert ui_call(base, OPEN_NS, "list") == 401
        # Claims altered after signing (here: claiming to be the admin) no
        # longer match the IdP signature.
        header, payload, signature = user["IDToken"].split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
        claims["email"] = ADMIN_USER
        forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        forged_id_token = f"{header}.{forged}.{signature}"
        assert ui_call(base, OPEN_NS, "list", user["AccessToken"], forged_id_token) == 401
        # A login callback whose state differs from the login's state cookie is refused.
        session, _, callback = ui_oidc_authorize(base, NOGROUP_TOKEN)
        query = {**dict(urllib.parse.parse_qsl(callback.query)), "state": "forged"}
        response = session.get(
            f"{base}{callback.path}", params=query, allow_redirects=False, timeout=30
        )
        assert response.status_code == 400, response.text


@pytest.mark.dependency(depends=["TestAuthRules::test_add_rules_grants_access"])
class TestScaleOut:
    """Auth enforcement across scaled units."""

    def test_auth_enforced_on_every_unit(self, juju_server_model: jubilant.Juju, fake_certs):
        """A scaled-out unit enforces the same policy."""
        scale(juju_server_model, APP_NAME, 2)
        try:
            unit = f"{APP_NAME}/1"
            install_fake_idp(juju_server_model, unit, fake_certs)

            for name in (UNIT, unit):
                target = unit_frontend(juju_server_model, name)
                assert probe(target, PYTHON_NAMESPACE, "list") == DENIED
                assert probe(target, PYTHON_NAMESPACE, "list", token=INVALID_TOKEN) == (
                    UNAUTHENTICATED
                )
                assert probe(target, PYTHON_NAMESPACE, "start", token=READER_TOKEN) == DENIED
                assert probe(target, PYTHON_NAMESPACE, "start", token=WRITER_TOKEN) == ALLOWED
        finally:
            scale(juju_server_model, APP_NAME, 1)


class TestWorkers:
    """Deployed workers authenticate with an OIDC service-account token."""

    @pytest.mark.usefixtures("worker_auth")
    @pytest.mark.parametrize("namespace,workflow_type,queue,suffix", WORKER_CASES)
    def test_workers_execute_workflows_under_auth(
        self, frontend, namespace, workflow_type, queue, suffix
    ):
        """The deployed workers fetch an OIDC token and execute workflows while auth is on.

        The worker charm injects the service-account credential as TEMPORAL_OIDC_*
        env vars; the worker exchanges it for a token at the fake /token endpoint
        (oidc-token-uri) and presents it as a bearer token. A completed workflow
        proves the worker's poll/complete calls were authorized, an unconfigured
        or anonymous worker would leave the workflow queued.
        """
        workflow_id = start_workflow(
            frontend, namespace, ADMIN_TOKEN, workflow_type=workflow_type, task_queue=queue,
            argument="auth-worker",
        )
        assert workflow_result(frontend, namespace, workflow_id, ADMIN_TOKEN) == (
            f"Hello world to auth-worker in {suffix}!"
        )

    @pytest.mark.usefixtures("worker_auth")
    def test_worker_without_grant_cannot_process_tasks(
        self, juju_server_model: jubilant.Juju, frontend
    ):
        """Revoking the worker identity's grant stalls its queue; restoring it resumes.

        Uses the go worker, which retries denied polls in-process (the python
        worker exits and is restarted by Pebble with backoff).
        """
        remove_rule(juju_server_model, **WORKER_GO_GRANT)
        try:
            workflow_id = start_workflow(
                frontend, GO_NAMESPACE, ADMIN_TOKEN, workflow_type="Workflow",
                task_queue=GO_TASK_QUEUE, argument="revoked-worker",
            )
            with pytest.raises(TimeoutError):
                workflow_result(frontend, GO_NAMESPACE, workflow_id, ADMIN_TOKEN, timeout=30)
        finally:
            add_rule(juju_server_model, **WORKER_GO_GRANT)
        # The queued workflow completes once the worker's polls are authorized again.
        assert workflow_result(frontend, GO_NAMESPACE, workflow_id, ADMIN_TOKEN, timeout=300) == (
            "Hello world to revoked-worker in go!"
        )


@pytest.mark.dependency(depends=["TestAuthRules::test_add_rules_grants_access"])
class TestAuthLifecycle:
    """Rule removal, admin-group reconfiguration and auth disable/re-enable."""

    def test_remove_rules_revokes_access(self, juju_server_model: jubilant.Juju, frontend):
        """Removing either the membership or the grant immediately revokes access."""
        juju = juju_server_model

        # Grant removed, membership kept.
        remove_rule(juju, group=WRITER_GROUP, namespace=PYTHON_NAMESPACE, role="writer")
        assert probe(frontend, PYTHON_NAMESPACE, "start", token=WRITER_TOKEN) == DENIED
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=WRITER_TOKEN) == DENIED
        # The multi-group user falls back to its remaining reader grant.
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=MULTI_TOKEN) == ALLOWED
        assert probe(frontend, PYTHON_NAMESPACE, "start", token=MULTI_TOKEN) == DENIED

        # Membership removed, grant kept.
        remove_rule(juju, user=READER_USER, group=READER_GROUP)
        assert has_rule(juju, group=READER_GROUP, namespace=PYTHON_NAMESPACE, role="reader")
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=READER_TOKEN) == DENIED

        # Admin group membership removed: system access is gone.
        remove_rule(juju, user=OPS_USER, group=OPS_GROUP)
        assert probe(frontend, "default", "register_namespace", token=OPS_TOKEN) == DENIED
        assert probe(frontend, GO_NAMESPACE, "list", token=OPS_TOKEN) == DENIED

        for rule in [*MEMBERSHIPS, *GRANTS]:
            remove_rule(juju, **rule)
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=MULTI_TOKEN) == DENIED
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=NSADMIN_TOKEN) == DENIED

    def test_admin_group_removed_from_config_loses_system_access(
        self, juju_server_model: jubilant.Juju, frontend
    ):
        """Dropping a group from auth-admin-groups revokes its members' system access.

        Membership in the group is untouched: the revocation comes from the
        re-rendered server config alone.
        """
        juju = juju_server_model
        add_rule(juju, user=OPS_USER, group=OPS_GROUP)
        try:
            assert probe(frontend, GO_NAMESPACE, "list", token=OPS_TOKEN) == ALLOWED
            juju.config(APP_NAME, {"auth-admin-groups": ADMIN_GROUP})
            wait_server_applied(juju, absent=(OPS_GROUP,))
            assert probe(frontend, GO_NAMESPACE, "list", token=OPS_TOKEN) == DENIED
            assert probe(frontend, GO_NAMESPACE, "list", token=ADMIN_TOKEN) == ALLOWED
        finally:
            juju.config(APP_NAME, {"auth-admin-groups": AUTH_CONFIG["auth-admin-groups"]})
            wait_server_applied(juju, present=(AUTH_CONFIG["auth-admin-groups"],))
            remove_rule(juju, user=OPS_USER, group=OPS_GROUP)

    def test_auth_can_be_disabled_and_reenabled(self, juju_server_model: jubilant.Juju, frontend):
        """auth-enabled=false turns off AuthN and AuthZ; re-enabling re-applies both."""
        juju = juju_server_model
        juju.config(APP_NAME, {"auth-enabled": "false"})
        wait_server_applied(juju, absent=("AUTH_ENABLED",))
        assert probe(frontend, PYTHON_NAMESPACE, "list") == ALLOWED
        # Credentials are not even inspected while auth is off.
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=INVALID_TOKEN) == ALLOWED

        juju.config(APP_NAME, {"auth-enabled": "true"})
        wait_server_applied(juju, present=("AUTH_ENABLED",))
        assert probe(frontend, PYTHON_NAMESPACE, "list") == DENIED
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=INVALID_TOKEN) == UNAUTHENTICATED
        # The admin membership added by the fixture survived the toggle.
        assert probe(frontend, PYTHON_NAMESPACE, "list", token=ADMIN_TOKEN) == ALLOWED


@pytest.fixture(scope="class")
def frontend_tls(auth_enabled):
    """Put the temporal-k8s frontend on TLS for one class and hand its clients the CA.

    Relates temporal-k8s:frontend-certificates, temporal-admin-k8s:receive-ca-cert
    and, only when the deployed UI charm defines it, temporal-ui-k8s:receive-ca-cert
    to the self-signed-certificates app deployed by the justfile,
    and removes the relations on teardown.

    Yields whether the UI was wired to the CA, so the UI-over-TLS test can
    skip on charm revisions that cannot receive it.
    """
    juju = auth_enabled
    ui_ca = charm_has_endpoint(juju, UI_APP, "receive-ca-cert")
    remove_relation(juju, f"{APP_NAME}:frontend-certificates", SSC_APP)
    remove_relation(juju, f"{ADMIN_APP}:receive-ca-cert", SSC_APP)
    if ui_ca:
        remove_relation(juju, f"{UI_APP}:receive-ca-cert", SSC_APP)
    juju.integrate(f"{APP_NAME}:frontend-certificates", SSC_APP)
    juju.integrate(f"{ADMIN_APP}:receive-ca-cert", SSC_APP)
    if ui_ca:
        juju.integrate(f"{UI_APP}:receive-ca-cert", SSC_APP)
    try:
        ui = (UI_APP,) if ui_ca else ()
        # Each CA consumer can dial TLS once it sees both the CA (from the
        # certificates provider) and tls=true on host-info (published by
        # temporal-k8s once its own certificate arrived).
        for app in (ADMIN_APP, *ui):
            unit = f"{app}/0"
            wait_until(
                functools.partial(has_frontend_ca, juju, unit),
                f"{unit} to receive the frontend CA and tls=true",
                timeout=600,
            )
        wait_active(juju, APP_NAME, ADMIN_APP, SSC_APP, *ui, timeout=600)
        # Positive check that the frontend actually serves TLS: the relation
        # alone doesn't guarantee it (cert issuance is async), and plaintext
        # clients would otherwise silently pass.
        out = juju.ssh(
            UNIT,
            "grep -A20 '^        frontend:' /etc/temporal/config/charm.yaml"
            " | grep -c 'certFile: /'",
            container="temporal",
        )
        assert int(out.strip()) > 0, "frontend TLS not enabled in rendered config"
        yield ui_ca
    finally:
        remove_relation(juju, f"{APP_NAME}:frontend-certificates", SSC_APP)
        remove_relation(juju, f"{ADMIN_APP}:receive-ca-cert", SSC_APP)
        if ui_ca:
            remove_relation(juju, f"{UI_APP}:receive-ca-cert", SSC_APP)
        wait_active(juju)


@pytest.fixture(scope="class")
def worker_tls(worker_auth, frontend_tls, auth_enabled, juju_workers_model):
    """Wire the workers to the TLS frontend over the cross-model host-info path.

    temporal-k8s:temporal-host-info is offered and consumed into the workers
    model (the relation carries host, port and the tls flag), tls-root-cas is
    set to the CA that issued the frontend cert (the charm only accepts it
    once host-info reports tls=true), and the workload dials TLS using
    TEMPORAL_TLS_ROOT_CAS.

    Yields (svc_domain, ca_cert) for the test-side TLS client.
    """
    server, workers = auth_enabled, juju_workers_model
    svc_domain = f"{APP_NAME}.{server.model}.svc.cluster.local"
    # Clean up anything an interrupted run left behind.
    undo_worker_tls(workers)
    remove_cmr(workers, server)

    server.offer(APP_NAME, endpoint="temporal-host-info")
    workers.consume(f"{server.model}.{APP_NAME}", owner="admin")
    try:
        for app in WORKER_APPS:
            workers.integrate(f"{app}:temporal-host-info", APP_NAME)
        # host-info reports tls=true on arrival, so the workers go blocked
        # asking for tls-root-cas: wait only for the hooks to settle.
        workers.wait(
            lambda s: jubilant.all_agents_idle(s, *WORKER_APPS),
            successes=3,
            error=jubilant.any_error,
            timeout=600,
        )
        ca = run_action(server, f"{SSC_APP}/0", "get-ca-certificate").results["ca-certificate"]
        for app in WORKER_APPS:
            workers.config(app, {"tls-root-cas": ca})
        # Positive checks that TLS is configured on the workers: the host
        # comes from the host-info relation (the SAN-covered
        # svc.cluster.local name) and the CA is injected.
        for app in WORKER_APPS:
            wait_for_plan(
                workers,
                f"{app}/0",
                present=(f"TEMPORAL_HOST: {svc_domain}", "BEGIN CERTIFICATE"),
            )
        wait_active(workers, *WORKER_APPS, timeout=600)
        yield svc_domain, ca
    finally:
        # Every step is best-effort and presence-checked so a partial failure
        # cannot leave later tests a TLS-only frontend. The certs relation is
        # removed here, before frontend_tls's teardown, and removed *first*:
        # the workers cannot reach the frontend while it restarts either way,
        # but once it serves plaintext again their config reset below lands on
        # a working frontend and converges on the first replan, resetting the
        # workers first would instead leave them dialling plaintext at a still
        # TLS frontend until some later hook happened to replan them.
        remove_relation(server, f"{APP_NAME}:frontend-certificates", SSC_APP)
        wait_serving(unit_frontend(server), timeout=300)
        undo_worker_tls(workers)
        remove_cmr(workers, server)
        try:
            wait_active(workers, *WORKER_APPS, timeout=600)
        except (jubilant.WaitError, TimeoutError):
            logger.warning("workers did not return to active on the plaintext frontend")
        wait_active(server)


class TestTls:
    """Auth over a TLS frontend: the admin cli, the UI and both workers.

    The class shares one certificate + cross-model cycle through class-scoped
    fixtures, which restore the plaintext frontend when the class ends, so
    the class can run on its own or anywhere in the module.
    """

    def test_admin_cli_over_tls(self, juju_server_model: jubilant.Juju, frontend_tls):
        """--api-key on a TLS frontend: allowed with a valid key, refused otherwise.

        The cli action builds the TLS channel itself from host_info.tls plus the
        CA received over receive-ca-cert.
        """
        juju = juju_server_model
        task = admin_cli(juju, f"--api-key={ADMIN_TOKEN} operator namespace list")
        assert task.status == "completed", task.results
        # Assert the auth error, not just any failure, a broken channel fails differently.
        for credentials in (f"--api-key={INVALID_TOKEN} ", ""):
            task = admin_cli(juju, f"{credentials}operator namespace list")
            assert task.status == "failed" and "Request unauthorized" in task.message, task.results

    def test_plaintext_client_refused(self, frontend, frontend_tls):
        """The TLS frontend refuses plaintext clients: no client can downgrade around TLS."""
        with pytest.raises(RuntimeError):
            health_check(frontend)

    @pytest.mark.parametrize(
        "token,namespace,expected",
        [
            pytest.param(None, PYTHON_NAMESPACE, 403, id="anonymous"),
            pytest.param(INVALID_TOKEN, OPEN_NS, 403, id="invalid-token"),
            pytest.param(NOGROUP_TOKEN, OPEN_NS, 200, id="open-access-user"),
            pytest.param(NOGROUP_TOKEN, PYTHON_NAMESPACE, 403, id="open-access-user-other-ns"),
            pytest.param(ADMIN_TOKEN, PYTHON_NAMESPACE, 200, id="system-admin"),
        ],
    )
    def test_ui_api_over_tls(
        self, juju_server_model: jubilant.Juju, frontend_tls, token, namespace, expected
    ):
        """The UI keeps proxying to a TLS frontend once it has the CA over receive-ca-cert.

        Only charms defining receive-ca-cert can build the TLS channel; older
        revisions lose frontend access for the whole TLS window and this test
        skips. A 403 answer also proves the channel works: only a reached
        frontend can refuse a caller (a broken channel gives 5xx). The role
        rules are revoked by now, so only config-based access is checked.
        """
        if not frontend_tls:
            pytest.skip("deployed temporal-ui-k8s has no receive-ca-cert endpoint")
        base = ui_address(juju_server_model)
        assert ui_call(base, namespace, "list", token) == expected

    @pytest.mark.parametrize("namespace,workflow_type,queue,suffix", WORKER_CASES)
    def test_workers_execute_workflows_over_tls(
        self, juju_server_model: jubilant.Juju, worker_tls, namespace, workflow_type, queue, suffix
    ):
        """Both workers execute workflows over the TLS frontend with their OIDC token."""
        svc_domain, ca = worker_tls
        target = unit_frontend(juju_server_model)
        tls = {"tls_ca": ca, "tls_domain": svc_domain}
        workflow_id = start_workflow(
            target, namespace, ADMIN_TOKEN, workflow_type=workflow_type, task_queue=queue,
            argument="tls-worker", **tls,
        )
        assert workflow_result(target, namespace, workflow_id, ADMIN_TOKEN, **tls) == (
            f"Hello world to tls-worker in {suffix}!"
        )
