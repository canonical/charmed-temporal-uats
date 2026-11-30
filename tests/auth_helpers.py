# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Helpers for testing Temporal authentication and authorization enforcement.

A fake tokeninfo endpoint runs in the charm container, the workload resolves
www.googleapis.com to loopback and trusts a test CA, and the server's real
token-verification path is exercised end to end without real Google
credentials. The same fake also acts as the OIDC provider for UI login.

"""

import asyncio
import base64
import datetime
import json
import logging
import pathlib
import subprocess
import tempfile
import time
import urllib.parse
import uuid

import jubilant
import requests
from google.protobuf.duration_pb2 import Duration
from temporalio.api.enums.v1 import TaskQueueKind
from temporalio.api.namespace.v1 import UpdateNamespaceInfo
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import (
    ListNamespacesRequest,
    ListWorkflowExecutionsRequest,
    PollWorkflowTaskQueueRequest,
    RegisterNamespaceRequest,
    UpdateNamespaceRequest,
)
from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode, TLSConfig

logger = logging.getLogger(__name__)

ALLOWED = "allowed"
DENIED = "denied"
UNAUTHENTICATED = "unauthenticated"

APP_NAME = "temporal-k8s"
UNIT = f"{APP_NAME}/0"
OPENFGA_APP = "openfga-k8s"
ADMIN_APP = "temporal-admin-k8s"
SSC_APP = "self-signed-certificates"
UI_APP = "temporal-ui-k8s"
UI_PORT = 8080
WORKER_APPS = ("temporal-worker-k8s-python", "temporal-worker-k8s-go")
WORKER_CONTAINER = "temporal-worker"

FAKE_IDP_DIR = pathlib.Path(__file__).parent / "fake_idp"
FAKE_CLIENT_ID = "test-client-id.apps.googleusercontent.com"
FAKE_CLIENT_SECRET = "test-client-secret"
# Plain-HTTP port of the fake (token exchange + OIDC provider), reachable from
# other pods via the temporal unit address.
FAKE_IDP_PORT = 8443
AUTH_MODEL_PATH = pathlib.Path(__file__).parent / "temporal_auth_model.json"
REMOTE_DIR = "/tmp/fake-idp"
# Go also loads every file in /etc/ssl/certs, so the test CA is trusted without
# touching the system bundle.
WORKLOAD_CA_PATH = "/etc/ssl/certs/fake-idp-test-ca.pem"
WORKLOAD_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
HOSTS_ENTRY = "127.0.0.1 www.googleapis.com"

# Fixed name for the register_namespace probe, so the shared deployment gains
# at most one namespace instead of a new one per authorized probe.
REGISTER_PROBE_NAMESPACE = "auth-register-probe"


class AuthenticationRejected(Exception):
    """The frontend rejected the presented credentials before any authorization."""


# --- Fake IdP (Google stand-in) ---------------------------------------------


def generate_fake_idp_certs(directory: pathlib.Path):
    """Create the fake's test CA, www.googleapis.com certificate and signing keys.

    Args:
        directory: Output directory.
    """

    def openssl(*args):
        """Run openssl in the output directory.

        Args:
            args: openssl arguments.
        """
        subprocess.run(["openssl", *args], cwd=directory, check=True, capture_output=True)  # nosec

    openssl(
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=fake-idp-test-ca",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign",
        "-keyout", "ca.key", "-out", "ca.crt",
    )  # fmt: skip
    openssl(
        "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=www.googleapis.com",
        "-keyout", "server.key", "-out", "server.csr",
    )  # fmt: skip
    (directory / "server.ext").write_text(
        "subjectAltName=DNS:www.googleapis.com\nextendedKeyUsage=serverAuth\n", encoding="utf-8"
    )
    openssl(
        "x509", "-req", "-in", "server.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
        "-days", "2", "-extfile", "server.ext", "-out", "server.crt",
    )  # fmt: skip
    # Throwaway service-account key for the worker auth secret. The charm only
    # requires it to be present; the test workers never sign with it.
    openssl("genrsa", "-out", "sa.key", "2048")
    # Key the fake OIDC provider signs UI-login ID tokens with (served on /jwks).
    # -traditional writes PKCS#1, the one format fake_idp.py's stdlib parser reads.
    openssl("genrsa", "-traditional", "-out", "idp.key", "2048")


def make_cert_dir() -> pathlib.Path:
    """Create a temporary directory holding the fake IdP certificates and keys.

    Returns:
        The directory path.
    """
    directory = pathlib.Path(tempfile.mkdtemp(prefix="fake-idp-"))
    generate_fake_idp_certs(directory)
    return directory


def install_fake_idp(juju: jubilant.Juju, unit: str, certs: pathlib.Path):
    """Install the fake IdP on a unit and point the workload's Google lookups at it.

    The fake runs in the charm container (shared pod network namespace). The
    workload resolves www.googleapis.com to loopback, trusts the test CA, and is
    restarted so the Go TLS roots are reloaded. Pod recreation reverts all of it.

    Args:
        juju: Jubilant Juju object.
        unit: Temporal unit name.
        certs: Directory produced by generate_fake_idp_certs.
    """
    # Start from an empty request log so tests only see requests of this run.
    juju.ssh(unit, f"mkdir -p {REMOTE_DIR} && rm -f {REMOTE_DIR}/fake_idp.log")
    for name in ("server.crt", "server.key", "idp.key"):
        juju.scp(certs / name, f"{unit}:{REMOTE_DIR}/{name}")
    juju.scp(FAKE_IDP_DIR / "fake_idp.py", f"{unit}:{REMOTE_DIR}/fake_idp.py")
    start_fake_idp(juju, unit)

    juju.scp(certs / "ca.crt", f"{unit}:/tmp/fake-idp-ca.crt", container="temporal")
    juju.ssh(
        unit,
        f"mkdir -p /etc/ssl/certs && cp /tmp/fake-idp-ca.crt {WORKLOAD_CA_PATH} && "
        f"(grep -q 'www.googleapis.com' /etc/hosts || echo '{HOSTS_ENTRY}' >> /etc/hosts)",
        container="temporal",
    )
    restart_workload(juju, unit)


def uninstall_fake_idp(juju: jubilant.Juju, unit: str):
    """Revert install_fake_idp so the unit trusts only the real Google endpoint again.

    Args:
        juju: Jubilant Juju object.
        unit: Temporal unit name.
    """
    stop_fake_idp(juju, unit)
    juju.ssh(unit, f"rm -rf {REMOTE_DIR}")
    # /etc/hosts is a kubelet bind mount: rewrite it in place rather than replacing it.
    juju.ssh(
        unit,
        f"rm -f {WORKLOAD_CA_PATH} /tmp/fake-idp-ca.crt && "
        "grep -v 'www.googleapis.com' /etc/hosts > /tmp/hosts.uat; "
        "cat /tmp/hosts.uat > /etc/hosts && rm -f /tmp/hosts.uat",
        container="temporal",
    )
    restart_workload(juju, unit)


def start_fake_idp(juju: jubilant.Juju, unit: str):
    """(Re)start the fake tokeninfo endpoint in a unit's charm container.

    Args:
        juju: Jubilant Juju object.
        unit: Temporal unit name.
    """
    stop_fake_idp(juju, unit)
    juju.ssh(
        unit,
        f"cd {REMOTE_DIR} && (setsid nohup python3 fake_idp.py server.crt server.key idp.key "
        ">> fake_idp.log 2>&1 < /dev/null & echo $! > pid)",
    )
    # Wait until it accepts connections so the next request is not a false outage.
    juju.ssh(
        unit,
        'for i in $(seq 1 30); do python3 -c "import socket; '
        "socket.create_connection(('127.0.0.1', 443), 1)\" 2>/dev/null && exit 0; sleep 1; done; exit 1",
    )


def stop_fake_idp(juju: jubilant.Juju, unit: str):
    """Stop the fake tokeninfo endpoint in a unit's charm container, if running.

    Args:
        juju: Jubilant Juju object.
        unit: Temporal unit name.
    """
    juju.ssh(
        unit,
        f"cd {REMOTE_DIR} 2>/dev/null && test -f pid && "
        "(kill $(cat pid) 2>/dev/null; rm -f pid; sleep 1); true",
    )


def restart_workload(juju: jubilant.Juju, unit: str):
    """Restart temporal-server through Pebble so Go reloads its TLS roots, then wait for it.

    Pebble is used directly (rather than the charm's "restart" action) so the
    step does not depend on the charm revision and leaves the unit status alone.
    Only valid while the frontend is plaintext (the readiness check is).

    Args:
        juju: Jubilant Juju object.
        unit: Temporal unit name.
    """
    juju.ssh(
        unit,
        "PEBBLE_SOCKET=/charm/containers/temporal/pebble.socket /charm/bin/pebble restart temporal-server",
    )
    wait_serving(unit_frontend(juju, unit))


def fake_idp_requests(juju: jubilant.Juju, unit: str) -> list[str]:
    """Return the request lines logged by the fake on a unit.

    Args:
        juju: Jubilant Juju object.
        unit: Temporal unit name.

    Returns:
        Logged request lines, e.g. 'fake-idp "GET /oauth2/v3/tokeninfo HTTP/1.1" 200 -'.
    """
    out = juju.ssh(unit, f"cat {REMOTE_DIR}/fake_idp.log 2>/dev/null || true")
    return [line for line in out.splitlines() if line.startswith("fake-idp ")]


def unit_ip(juju: jubilant.Juju, unit: str = UNIT) -> str:
    """Return a temporal-k8s unit's pod address."""
    return juju.status().apps[APP_NAME].units[unit].address


def unit_frontend(juju: jubilant.Juju, unit: str = UNIT, port: int = 7233) -> str:
    """Return the gRPC address ({ip}:{port}) of a unit's frontend."""
    return f"{unit_ip(juju, unit)}:{port}"


def fake_idp_url(juju: jubilant.Juju) -> str:
    """Return the fake's plain-HTTP base URL (token exchange, OIDC issuer) on the first unit."""
    return f"http://{unit_ip(juju)}:{FAKE_IDP_PORT}"


# --- gRPC probes and clients ------------------------------------------------


def _is_permission_denied(err: BaseException) -> bool:
    """Return whether an error is a Temporal PermissionDenied response.

    Args:
        err: Error raised by the Temporal client.

    Returns:
        True for PermissionDenied.
    """
    if isinstance(err, RPCError):
        return err.status == RPCStatusCode.PERMISSION_DENIED
    # Client.connect surfaces connection-time RPC failures as a RuntimeError.
    message = str(err)
    return isinstance(err, RuntimeError) and (
        "PermissionDenied" in message or "Request unauthorized" in message
    )


def _metadata(token: str | None, header: str | None) -> dict[str, str]:
    """Build the gRPC authorization metadata.

    Args:
        token: Bearer token to send, if any.
        header: Raw authorization header value; overrides token.

    Returns:
        The metadata.
    """
    if header is not None:
        return {"authorization": header}
    if token is not None:
        return {"authorization": f"Bearer {token}"}
    return {}


async def _connect(
    target: str,
    namespace: str = "default",
    token: str | None = None,
    tls_ca: str | None = None,
    tls_domain: str | None = None,
) -> Client:
    """Connect a client, over TLS when tls_ca is given.

    Args:
        target: Frontend gRPC address.
        namespace: Client namespace.
        token: Bearer token to send, if any.
        tls_ca: PEM root CA to verify the frontend cert with.
        tls_domain: TLS verification domain when dialling an address the
            frontend certificate does not cover (e.g. a unit IP).

    Returns:
        The client.
    """
    tls = (
        TLSConfig(
            server_root_ca_cert=tls_ca.encode(),
            domain=tls_domain,
            verification_server_name=tls_domain,
        )
        if tls_ca
        else False
    )
    return await Client.connect(
        target, namespace=namespace, rpc_metadata=_metadata(token, None), tls=tls
    )


async def _start(
    client: Client, workflow_type="SayHello", task_queue="auth-test", argument="auth"
):
    """Start a workflow and return its ID.

    The default queue has no worker, so the execution stays open until it is
    terminated or its execution timeout expires.
    """
    handle = await client.start_workflow(
        workflow_type,
        argument,
        id=f"auth-{uuid.uuid4().hex[:12]}",
        task_queue=task_queue,
        execution_timeout=datetime.timedelta(minutes=10),
    )
    return handle.id


async def _start_and_terminate(client: Client, _namespace: str, _workflow_id: str | None):
    """Start a workflow and terminate it again."""
    workflow_id = await _start(client)
    await client.get_workflow_handle(workflow_id).terminate("auth test cleanup")


async def _register_namespace(client: Client, _namespace: str, _workflow_id: str | None):
    """Register the probe namespace; an existing one still proves authorization.

    The authorizer runs before the handler, so AlreadyExists is only ever
    returned to a caller who was allowed to register it.
    """
    try:
        await client.workflow_service.register_namespace(
            RegisterNamespaceRequest(
                namespace=REGISTER_PROBE_NAMESPACE,
                workflow_execution_retention_period=Duration(seconds=86400),
            )
        )
    except RPCError as err:
        if err.status != RPCStatusCode.ALREADY_EXISTS:
            raise


# Each operation maps to a single Temporal API whose upstream access level is
# noted (go.temporal.io/server/common/api/metadata.go).
_OPERATIONS = {
    # ListWorkflowExecutions: namespace / read-only.
    "list": lambda c, ns, _: c.workflow_service.list_workflow_executions(
        ListWorkflowExecutionsRequest(namespace=ns, page_size=1)
    ),
    # StartWorkflowExecution + TerminateWorkflowExecution: namespace / write.
    "start": _start_and_terminate,
    # DescribeWorkflowExecution: namespace / read-only.
    "describe_workflow": lambda c, _ns, wf: c.get_workflow_handle(wf).describe(),
    # SignalWorkflowExecution: namespace / write.
    "signal_workflow": lambda c, _ns, wf: c.get_workflow_handle(wf).signal("auth-probe"),
    # TerminateWorkflowExecution: namespace / write.
    "terminate_workflow": lambda c, _ns, wf: c.get_workflow_handle(wf).terminate("auth probe"),
    # PollWorkflowTaskQueue: namespace / write, the call a worker makes. The
    # deadline sits above the server's 2s long-poll minimum, so an authorized
    # poll on this (always empty) queue returns an empty task instead of blocking.
    "poll_workflow_task": lambda c, ns, _: c.workflow_service.poll_workflow_task_queue(
        PollWorkflowTaskQueueRequest(
            namespace=ns,
            task_queue=TaskQueue(
                name="auth-poll-probe", kind=TaskQueueKind.TASK_QUEUE_KIND_NORMAL
            ),
            identity="uat-auth-probe",
        ),
        timeout=datetime.timedelta(seconds=5),
    ),
    # UpdateNamespace: namespace / admin.
    "update_namespace": lambda c, ns, _: c.workflow_service.update_namespace(
        UpdateNamespaceRequest(
            namespace=ns, update_info=UpdateNamespaceInfo(description="charmed-temporal-uats")
        )
    ),
    # RegisterNamespace: namespace / admin, scoped to the *new* namespace name,
    # so only system admins can create arbitrary namespaces.
    "register_namespace": _register_namespace,
    # ListNamespaces: cluster / read-only.
    "list_namespaces": lambda c, _ns, _wf: c.workflow_service.list_namespaces(
        ListNamespacesRequest(page_size=1)
    ),
}


async def _perform(
    target: str,
    namespace: str,
    operation: str,
    metadata: dict[str, str],
    workflow_id: str | None = None,
):
    """Connect and perform a single operation.

    Client.connect calls GetSystemInfo, which upstream exempts from
    authorization like the gRPC health check; credentials are still mapped to
    claims on that call, so a PermissionDenied at connect time can only come
    from the claim mapper rejecting the credentials.

    Args:
        target: Frontend gRPC address.
        namespace: Namespace to operate on.
        operation: A key of _OPERATIONS.
        metadata: gRPC metadata to send.
        workflow_id: Workflow targeted by the *_workflow operations.

    Returns:
        The operation's result.

    Raises:
        ValueError: If the operation is unknown.
    """
    if operation not in _OPERATIONS:
        raise ValueError(f"unknown operation {operation}")
    try:
        client = await Client.connect(target, namespace=namespace, rpc_metadata=metadata)
    except Exception as err:
        if _is_permission_denied(err):
            raise AuthenticationRejected(str(err)) from err
        raise
    return await _OPERATIONS[operation](client, namespace, workflow_id)


def probe(
    target: str,
    namespace: str,
    operation: str,
    token: str | None = None,
    header: str | None = None,
    workflow_id: str | None = None,
) -> str:
    """Perform an operation against a frontend and classify the outcome.

    A single attempt: callers wait for the server to serve (wait_serving,
    wait_server_applied) before probing, so any error that is not an auth
    decision (e.g. an unreachable frontend) is raised, never classified.

    Args:
        target: Frontend gRPC address.
        namespace: Namespace to operate on.
        operation: A key of _OPERATIONS.
        token: Bearer token to send, if any.
        header: Raw authorization header value; overrides token.
        workflow_id: Workflow targeted by the *_workflow operations.

    Returns:
        ALLOWED; UNAUTHENTICATED if the credentials were rejected (the claim
        mapper failed at connect time); DENIED if the credentials were
        accepted, or absent, but the authorizer denied the operation.
    """
    try:
        asyncio.run(_perform(target, namespace, operation, _metadata(token, header), workflow_id))
        result = ALLOWED
    except AuthenticationRejected:
        result = UNAUTHENTICATED
    except Exception as err:  # pylint: disable=broad-except
        if not _is_permission_denied(err):
            raise
        result = DENIED
    logger.info(
        "probe target=%s namespace=%s operation=%s token=%s header=%s -> %s",
        target, namespace, operation, token is not None, header is not None, result,
    )  # fmt: skip
    return result


def health_check(target: str) -> bool:
    """Run the gRPC health check against a frontend without credentials.

    Args:
        target: Frontend gRPC address.

    Returns:
        Whether the WorkflowService reports itself serving.
    """

    async def check():
        client = await Client.connect(target)
        return await client.service_client.check_health()

    return asyncio.run(check())


def start_workflow(
    target: str,
    namespace: str,
    token: str,
    workflow_type: str = "SayHello",
    task_queue: str = "auth-test",
    argument: str = "auth",
    tls_ca: str | None = None,
    tls_domain: str | None = None,
) -> str:
    """Start a workflow as the given user and return its ID.

    The default task queue has no worker, so the workflow stays open.

    Args:
        target: Frontend gRPC address.
        namespace: Namespace to start the workflow in.
        token: Bearer token of a user allowed to write to the namespace.
        workflow_type: Workflow type name.
        task_queue: Task queue to schedule it on.
        argument: The workflow's single argument.
        tls_ca: PEM CA when the frontend serves TLS.
        tls_domain: TLS verification name (see _connect).

    Returns:
        The workflow ID.
    """

    async def run():
        client = await _connect(target, namespace, token, tls_ca, tls_domain)
        workflow_id = await _start(client, workflow_type, task_queue, argument)
        logger.info(
            "started workflow %s type=%s queue=%s in %s",
            workflow_id,
            workflow_type,
            task_queue,
            namespace,
        )
        return workflow_id

    return asyncio.run(run())


def workflow_result(
    target: str,
    namespace: str,
    workflow_id: str,
    token: str,
    timeout: float = 120,
    tls_ca: str | None = None,
    tls_domain: str | None = None,
):
    """Wait for a workflow's result.

    Args:
        target: Frontend gRPC address.
        namespace: Namespace of the workflow.
        workflow_id: Workflow ID.
        token: Bearer token of a user allowed to read the namespace.
        timeout: Seconds to wait.
        tls_ca: PEM CA when the frontend serves TLS.
        tls_domain: TLS verification name (see _connect).

    Returns:
        The workflow result.

    Raises:
        TimeoutError: If the workflow did not complete in time.
    """

    async def run():
        client = await _connect(target, namespace, token, tls_ca, tls_domain)
        return await asyncio.wait_for(client.get_workflow_handle(workflow_id).result(), timeout)

    result = asyncio.run(run())
    logger.info("workflow %s in %s completed: %s", workflow_id, namespace, result)
    return result


# --- Juju plumbing ----------------------------------------------------------


def run_action(juju: jubilant.Juju, unit: str, action: str, **params) -> jubilant.Task:
    """Run an action and return its task, even if the action failed.

    Args:
        juju: Jubilant Juju object.
        unit: Unit to run the action on.
        action: Action name.
        params: Action parameters; ``None`` values are omitted.

    Returns:
        The action task.
    """
    given = {key: value for key, value in params.items() if value is not None}
    try:
        return juju.run(unit, action, given)
    except jubilant.TaskError as exc:
        return exc.task


def admin_cli(juju: jubilant.Juju, args: str) -> jubilant.Task:
    """Run the temporal-admin-k8s cli action."""
    return run_action(juju, f"{ADMIN_APP}/0", "cli", args=args)


def wait_until(condition, what: str, timeout: float = 300, interval: float = 5):
    """Poll condition() until it is truthy and return its value.

    Only for observable preconditions (published relation data, a rendered
    plan, a serving port), never for the outcome a test asserts, which must
    hold on the first check.

    Raises:
        TimeoutError: If the condition never held.
    """
    logger.info("waiting for %s (timeout=%ss)", what, timeout)
    deadline = time.monotonic() + timeout
    while not (result := condition()):
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(interval)
    return result


def relation_present(juju: jubilant.Juju, app_endpoint: str) -> bool:
    """Return whether the app's endpoint ("app:endpoint") currently has a relation."""
    app, endpoint = app_endpoint.split(":", 1)
    return endpoint in juju.status().apps[app].relations


def restore_config(juju: jubilant.Juju, app: str, original: dict):
    """Set config keys back to their original values; keys that were unset are reset."""
    juju.config(
        app,
        {key: value for key, value in original.items() if value is not None},
        reset=[key for key, value in original.items() if value is None],
    )


def has_frontend_ca(juju: jubilant.Juju, unit: str) -> bool:
    """Return whether a frontend client unit can dial TLS: it has the CA and tls=true.

    The CA comes from the certificates provider over receive-ca-cert; tls=true
    comes from temporal-k8s over temporal-host-info once its own certificate
    arrived. Both arrive asynchronously and independently.
    """
    ca = relation_data(juju, unit, "receive-ca-cert")
    host = relation_data(juju, unit, "temporal-host-info")
    return ("certificates" in ca or "ca" in ca) and host.get("tls") == "true"


def relation_data(juju: jubilant.Juju, unit: str, endpoint: str) -> dict:
    """Return the data a unit sees from the remote side of an endpoint (app + units merged)."""
    info = json.loads(juju.cli("show-unit", unit, "--format", "json"))[unit]
    for relation in info.get("relation-info", []):
        if relation["endpoint"] == endpoint:
            data = dict(relation.get("application-data", {}))
            for remote in relation.get("related-units", {}).values():
                data.update(remote.get("data", {}))
            return data
    return {}


def charm_has_endpoint(juju: jubilant.Juju, app: str, endpoint: str) -> bool:
    """Return whether the deployed app's charm metadata defines the endpoint."""
    out = juju.cli("show-application", app, "--format", "json")
    return endpoint in json.loads(out)[app].get("endpoint-bindings", {})


def wait_active(juju: jubilant.Juju, *apps: str, timeout: float = 900):
    """Wait until the apps (default temporal-k8s) are active and their agents idle."""
    apps = apps or (APP_NAME,)
    return juju.wait(
        lambda s: jubilant.all_active(s, *apps) and jubilant.all_agents_idle(s, *apps),
        successes=3,
        error=jubilant.any_error,
        timeout=timeout,
    )


def wait_for_plan(
    juju: jubilant.Juju,
    unit: str,
    present: tuple[str, ...] = (),
    absent: tuple[str, ...] = (),
    container: str = WORKER_CONTAINER,
    timeout: float = 300,
):
    """Poll a unit's Pebble plan until it contains/lacks the given strings.

    juju.wait() can report a model idle before a just-queued hook has run; the
    plan is the workload-side proof that the charm applied a config change.
    """

    def applied():
        plan = juju.ssh(unit, "/charm/bin/pebble plan", container=container)
        return all(s in plan for s in present) and not any(s in plan for s in absent)

    wait_until(applied, f"{unit} plan with {present} and without {absent}", timeout)


def wait_serving(target: str, timeout: float = 180):
    """Wait until a plaintext frontend answers the gRPC health check again."""

    def serving():
        try:
            return health_check(target)
        except RuntimeError:  # connection refused/reset while the server starts
            return False

    wait_until(serving, f"{target} to serve gRPC", timeout, interval=3)


def wait_server_applied(juju: jubilant.Juju, present=(), absent=()):
    """Wait until every temporal-k8s unit runs with a config change and serves again.

    The charm renders the auth settings into the Pebble plan: plan first (the
    hook applied the change), then settled hooks (the replan finished), then
    the health check (the restarted server is up). Each step is the
    observable signal of the previous one having completed.
    """
    units = list(juju.status().apps[APP_NAME].units)
    for unit in units:
        wait_for_plan(juju, unit, present, absent, container="temporal")
    wait_active(juju)
    for unit in units:
        wait_serving(unit_frontend(juju, unit))


def has_rule(juju: jubilant.Juju, **rule) -> bool:
    """Return whether an OpenFGA rule holds, according to check-auth-rule.

    rule is one of the action's combinations: user+group, user+namespace+role
    (resolves the role hierarchy) or group+namespace+role.
    """
    task = run_action(juju, UNIT, "check-auth-rule", **rule)
    assert task.status == "completed", f"check-auth-rule failed: {task.results}"
    return task.results.get("output") == "True"


def add_rule(juju: jubilant.Juju, **rule):
    """Run add-auth-rule and assert it took effect; skips rules that already exist."""
    if has_rule(juju, **rule):
        logger.info("rule already present, skipping add-auth-rule: %s", rule)
        return
    logger.info("add-auth-rule: %s", rule)
    task = run_action(juju, UNIT, "add-auth-rule", **rule)
    assert task.status == "completed", f"add-auth-rule failed: {task.results}"
    assert has_rule(juju, **rule), f"rule missing after add-auth-rule: {rule}"


def remove_rule(juju: jubilant.Juju, **rule):
    """Run remove-auth-rule and assert it took effect; skips rules already absent."""
    if not has_rule(juju, **rule):
        logger.info("rule already absent, skipping remove-auth-rule: %s", rule)
        return
    logger.info("remove-auth-rule: %s", rule)
    task = run_action(juju, UNIT, "remove-auth-rule", **rule)
    assert task.status == "completed", f"remove-auth-rule failed: {task.results}"
    assert not has_rule(juju, **rule), f"rule still present after remove-auth-rule: {rule}"


def create_authorization_model(juju: jubilant.Juju):
    """Create the OpenFGA authorization model through the charm action.

    Args:
        juju: Jubilant Juju object.

    Raises:
        AssertionError: If the action never succeeds.
    """
    model_data = json.dumps(
        json.loads(AUTH_MODEL_PATH.read_text(encoding="utf-8")), separators=(",", ":")
    )
    for i in range(10):
        task = run_action(juju, UNIT, "create-authorization-model", model=model_data)
        logger.info("attempt %s -> action result %s %s", i, task.status, task.results)
        if (
            task.status == "completed"
            and task.return_code == 0
            and task.results == {"result": "successfully created authorization model"}
        ):
            return
        time.sleep(2)
    raise AssertionError(
        f"create-authorization-model never succeeded: {task.status} {task.results}"
    )


def scale(juju: jubilant.Juju, app: str, units: int):
    """Scale the application to the provided number of units and wait for idle.

    Args:
        juju: Jubilant Juju object.
        app: Application to be scaled.
        units: Number of units required.
    """
    juju.cli("scale-application", app, str(units))
    # Only hook errors fail fast: a unit being removed briefly reports
    # "blocked" while its pod is killed, which is not a failure.
    juju.wait(
        lambda status: (
            len(status.apps[app].units) == units
            and jubilant.all_active(status, app)
            and jubilant.all_agents_idle(status, app)
        ),
        error=jubilant.any_error,
        successes=5,
        timeout=600,
    )
    assert len(juju.status().apps[app].units) == units


def remove_relation(juju: jubilant.Juju, app_endpoint: str, other: str):
    """Remove a relation if present and wait until juju has fully dropped it.

    A dying relation stays in status until its relation-broken hooks ran, so
    waiting for it to disappear orders later steps after those hooks.
    """
    if not relation_present(juju, app_endpoint):
        return
    juju.remove_relation(app_endpoint, other)
    app, endpoint = app_endpoint.split(":", 1)
    juju.wait(lambda s: endpoint not in s.apps[app].relations, timeout=300)


def undo_worker_tls(workers: jubilant.Juju):
    """Remove per-worker TLS leftovers (tls-root-cas + host-info relation), if any."""
    for app in WORKER_APPS:
        if workers.config(app).get("tls-root-cas"):
            workers.config(app, reset=["tls-root-cas"])
        remove_relation(workers, f"{app}:temporal-host-info", APP_NAME)


def remove_cmr(workers: jubilant.Juju, server: jubilant.Juju):
    """Remove the temporal-host-info saas and offer, if present.

    remove-saas is asynchronous and remove-offer refuses an offer that still
    has connections, so each removal waits for the state it depends on.
    """
    if APP_NAME in workers.status().app_endpoints:
        workers.cli("remove-saas", APP_NAME)
        workers.wait(lambda s: APP_NAME not in s.app_endpoints, timeout=300)
    if APP_NAME not in server.status().offers:
        return
    server.wait(lambda s: s.offers[APP_NAME].total_connected_count == 0, timeout=300)
    # remove-offer takes an offer URL and has no --model flag.
    server.cli("remove-offer", f"admin/{server.model}.{APP_NAME}", include_model=False)


# --- UI HTTP API ------------------------------------------------------------


def ui_address(juju: jubilant.Juju) -> str:
    """Return the base URL of the UI unit's HTTP server."""
    return f"http://{juju.status().apps[UI_APP].units[f'{UI_APP}/0'].address}:{UI_PORT}"


# UI HTTP API calls (grpc-gateway routes of the WorkflowService): a read
# (ListWorkflowExecutions) and a write (TerminateWorkflowExecution).
UI_OPERATIONS = {
    "list": ("GET", "/namespaces/{namespace}/workflows"),
    "terminate": ("POST", "/namespaces/{namespace}/workflows/{workflow_id}/terminate"),
}


def ui_call(
    base: str,
    namespace: str,
    operation: str,
    token: str | None = None,
    id_token: str | None = None,
    workflow_id: str | None = None,
) -> int:
    """Call the UI HTTP API like the UI's browser code does and return the status code.

    The access token is the bearer credential and the ID token goes in
    Authorization-Extras. Writes also carry ui-server's CSRF cookie + header
    pair, as the browser does: ui-server only skips its CSRF check when an
    Authorization header is present, so without it an anonymous write would
    be stopped by the CSRF check (400) and never reach the frontend.

    Args:
        base: UI base URL (ui_address).
        namespace: Namespace to operate on.
        operation: A key of UI_OPERATIONS.
        token: Access token, if any.
        id_token: ID token from a UI login, if any.
        workflow_id: Workflow targeted by "terminate".

    Returns:
        The HTTP status code.
    """
    method, path = UI_OPERATIONS[operation]
    url = f"{base}/api/v1{path.format(namespace=namespace, workflow_id=workflow_id)}"
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if id_token is not None:
        headers["Authorization-Extras"] = id_token
    body = None
    if method != "GET":
        # The cookie is marked Secure, so it is set by hand on this plain-HTTP call.
        csrf = requests.get(f"{base}/api/v1/settings", timeout=30).cookies["_csrf"]
        headers.update({"Cookie": f"_csrf={csrf}", "X-CSRF-Token": csrf})
        body = {"reason": "charmed-temporal-uats"}
    status = requests.request(method, url, headers=headers, json=body, timeout=30).status_code
    logger.info(
        "ui %s %s on %s token=%s id_token=%s -> %s",
        operation, namespace, base, token is not None, id_token is not None, status,
    )  # fmt: skip
    return status


def ui_oidc_authorize(base: str, login_hint: str):
    """Start a UI login and let the fake IdP authenticate login_hint.

    Returns:
        (session holding the UI's state/nonce cookies, the authorization
        request parameters the UI sent to the IdP, the callback URL the IdP
        redirected back to).
    """
    session = requests.Session()
    sso = session.get(f"{base}/auth/sso", allow_redirects=False, timeout=30)
    assert sso.status_code == 302, f"/auth/sso: {sso.status_code} {sso.text}"
    location = sso.headers["Location"]
    request = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))
    request["endpoint"] = location.split("?", 1)[0]
    idp = requests.get(
        location, params={"login_hint": login_hint}, allow_redirects=False, timeout=30
    )
    assert idp.status_code == 302, f"fake IdP /authorize: {idp.status_code} {idp.text}"
    return session, request, urllib.parse.urlsplit(idp.headers["Location"])


def ui_oidc_login(base: str, login_hint: str) -> tuple[dict, dict]:
    """Drive temporal-ui-k8s's OIDC authorization-code login without a browser.

    Mirrors the browser: /auth/sso redirects to the IdP, the fake IdP logs in
    the login_hint user and redirects back with a code, and the UI callback
    exchanges it and sets the user* cookies the UI's browser code reads. The
    callback is sent to the UI unit directly rather than the external URL.

    Returns:
        (authorization request parameters, session user from the user* cookies).
    """
    session, request, callback = ui_oidc_authorize(base, login_hint)
    done = session.get(
        f"{base}{callback.path}",
        params=urllib.parse.parse_qsl(callback.query),
        allow_redirects=False,
        timeout=30,
    )
    assert done.status_code == 303, f"UI callback: {done.status_code} {done.text}"
    chunks = sorted(
        (int(name[4:]), value)
        for name, value in session.cookies.items()
        if name.startswith("user") and name[4:].isdigit()
    )
    assert chunks, f"UI callback set no user cookie: {session.cookies.keys()}"
    return request, json.loads(base64.b64decode("".join(value for _, value in chunks)))
