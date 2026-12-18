"""Verify the control workflow owns startup failure and cancellation cleanup."""

import asyncio
import os
from contextlib import suppress
from datetime import timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

import aiohttp
import pytest
from flexmock import flexmock
from pydantic_ai.durable_exec.temporal import PydanticAIPlugin
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError
from temporalio.testing import ActivityEnvironment

from ymir.agents import temporal_worker, temporal_worker_pods
from ymir.agents.temporal_worker_pods import (
    GATEWAY_URL,
    READY_FILE,
    OpenShiftPodProvisioner,
    PodmanPodProvisioner,
    WorkerPod,
    WorkerPodConfig,
)
from ymir.agents.triage import ingress as ingress
from ymir.agents.triage import provisioning, service
from ymir.agents.triage.client import TriageIntent, submit_triage_intent, triage_issue_workflow_id
from ymir.agents.triage.provisioning import TRIAGE_WORKER_POD, OpenShiftTriagePodProvisioner
from ymir.agents.triage.publication import PublicationInputs
from ymir.agents.triage.worker import create_triage_control_worker

ADDRESS = os.getenv("TEMPORAL_TEST_ADDRESS")
POD_TEMPLATE = Path("openshift/templates/temporal-worker-pod.yml")


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [aiohttp.ClientConnectionError, TimeoutError])
async def test_worker_monitor_grace_covers_status_read_errors(monkeypatch, error_type):
    clock = iter([0, 29, 31, 60, 61])
    status_error = error_type("Status temporarily unavailable")
    outcomes = [status_error, False, True, False, status_error, status_error]
    polls = iter(outcomes)
    monkeypatch.setattr(temporal_worker_pods, "monotonic", lambda: next(clock))
    monkeypatch.setattr(temporal_worker_pods, "POLL_SECONDS", 0)

    async def ready(_pod):
        outcome = next(polls)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monitor = temporal_worker_pods.WorkerPodActivities(flexmock(ready=ready))
    pod = WorkerPod("ymir-triage-fixture", "RHEL-987654", True)
    with pytest.raises(ApplicationError, match="for 30 seconds") as caught:
        await ActivityEnvironment().run(monitor.watch_pod, pod)
    assert caught.value.type == temporal_worker_pods.WORKER_POD_UNAVAILABLE
    assert caught.value.__cause__ is status_error
    assert list(polls) == []


@pytest.mark.asyncio
async def test_worker_monitor_propagates_terminal_pod_failure():
    failure = ApplicationError("Pod exited", non_retryable=True)

    async def ready(_pod):
        raise failure

    monitor = temporal_worker_pods.WorkerPodActivities(flexmock(ready=ready))
    pod = WorkerPod("ymir-triage-fixture", "RHEL-987654", True)
    with pytest.raises(ApplicationError) as caught:
        await ActivityEnvironment().run(monitor.watch_pod, pod)
    assert caught.value is failure


@pytest.mark.asyncio
async def test_execution_worker_rejects_mounted_service_account_token(tmp_path, monkeypatch):
    token_path = tmp_path / "token"
    token_path.touch()
    check_token = partial(temporal_worker.verify_no_sa_token, token_path)
    monkeypatch.setattr(temporal_worker, "verify_no_sa_token", check_token)

    with pytest.raises(SystemExit) as error:
        await temporal_worker.serve_worker_pod(lambda *_: pytest.fail("Worker started with a token"))
    assert error.value.code == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("rootless", "userns_mode"), [(True, "keep-id:uid=1000,gid=1000"), (False, "host")])
async def test_podman_preserves_host_ownership_of_secret_binds(rootless, userns_mode):
    provisioner = PodmanPodProvisioner(
        ("podman-remote",),
        "network",
        {},
        {},
        "temporal:7233",
        "testing",
        "controller",
        TRIAGE_WORKER_POD,
        rootless=rootless,
    )
    provisioner.slots = ["slot"]
    pod = WorkerPod("ymir-triage-fixture", "RHEL-987654", True)
    target = "/home/mcp/keytab"
    template = {
        "Config": {"Env": []},
        "Image": "gateway",
        "Mounts": [{"Destination": target, "Source": "/fixtures/keytab", "RW": False}],
    }
    commands = []

    async def inspect(resource, _name):
        if resource == "pod" and commands:
            return {"Labels": {TRIAGE_WORKER_POD.execution_label: pod.name}}
        return None

    async def run(*args, **_kwargs):
        commands.append(args)
        return 0, ""

    flexmock(provisioner).should_receive("_inspect").replace_with(inspect)
    flexmock(provisioner).should_receive("_run").replace_with(run)
    assert await provisioner._slot(pod) == "slot"
    await provisioner._container(pod, "slot", "gateway", template, {target}, {}, ("python",))

    create, start = commands
    assert create[:2] == ("pod", "create")
    assert create[create.index("--userns") + 1] == userns_mode
    bindings = [start[index + 1] for index, arg in enumerate(start) if arg == "-v"]
    assert bindings == [f"{pod.name}:/git-repos:U,z", f"/fixtures/keytab:{target}:ro,z"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("dry_run_only", "dry_run"), [(False, False), (False, True), (True, True)])
async def test_podman_pod_passes_request_mode_to_both_containers(dry_run_only, dry_run):
    provisioner = PodmanPodProvisioner(
        ("podman-remote",),
        "network",
        {},
        {},
        "temporal:7233",
        "testing",
        "controller",
        TRIAGE_WORKER_POD,
        dry_run_only=dry_run_only,
    )
    launched = {}

    async def launch(pod, slot, role, template, mounts, env, command):
        launched[role] = env

    async def reserve(pod):
        return "slot"

    async def create_volume(*args):
        assert args[:2] == ("volume", "create")

    flexmock(provisioner).should_receive("_slot").replace_with(reserve)
    flexmock(provisioner).should_receive("_run").replace_with(create_volume)
    flexmock(provisioner).should_receive("_container").replace_with(launch)
    pod = WorkerPod("ymir-triage-fixture", "RHEL-987654", dry_run)
    await provisioner.create(pod)
    assert launched["worker"]["TEMPORAL_TASK_QUEUE"] == pod.task_queue
    assert launched["worker"]["MCP_GATEWAY_URL"] == GATEWAY_URL
    assert launched["gateway"]["MCP_BIND_HOST"] == "127.0.0.1"
    for env in launched.values():
        assert (env.get("JIRA_DRY_RUN") == "true") == dry_run
        assert (env.get("MOCK_JIRA") == "true") == dry_run_only


@pytest.mark.asyncio
async def test_podman_capacity_wait_returns_control_to_triage_admission():
    provisioner = PodmanPodProvisioner(
        ("podman-remote",), "network", {}, {}, "temporal:7233", "testing", "controller", TRIAGE_WORKER_POD
    )

    async def no_slot(pod):
        return None

    flexmock(provisioner).should_receive("_slot").replace_with(no_slot).once()
    flexmock(provisioner).should_receive("_container").never()
    with pytest.raises(ApplicationError) as error:
        await provisioner.create(
            WorkerPod("ymir-triage-fixture", "RHEL-987654", True), wait_for_capacity=False
        )
    assert error.value.type == "WorkerPodCapacityUnavailable"


@pytest.mark.parametrize("sustaining", [False, True])
@pytest.mark.parametrize("deadline_seconds", [None, 10200])
def test_openshift_triage_pod_manifest(sustaining, deadline_seconds):
    backend = OpenShiftTriagePodProvisioner(
        "testing", POD_TEMPLATE, "temporal.testing:7233", "testing", TRIAGE_WORKER_POD
    )
    pod = WorkerPod(
        "ymir-triage-fixture", "RHEL-987654", True, sustaining=sustaining, deadline_seconds=deadline_seconds
    )
    manifest = backend.manifest(pod)
    assert manifest["metadata"]["labels"]["ymir-triage-execution"] == pod.name
    assert manifest["metadata"]["namespace"] == "testing"
    assert manifest["spec"]["automountServiceAccountToken"] is False
    assert manifest["spec"]["activeDeadlineSeconds"] == (deadline_seconds or (3 * 60 + 50) * 60)
    assert {"name": "workspace", "emptyDir": {}} in manifest["spec"]["volumes"]

    containers = {container["name"]: container for container in manifest["spec"]["containers"]}
    worker, local_tools, gateway = (containers[name] for name in ("worker", "local-tools", "gateway"))
    assert {"name": "SUSTAINING", "value": str(sustaining).lower()} in worker["env"]
    vertex_volume = next(volume for volume in manifest["spec"]["volumes"] if volume["name"] == "vertex-key")
    vertex_mount = next(mount for mount in worker["volumeMounts"] if mount["name"] == "vertex-key")
    chat_configs = [
        name
        for source in worker["envFrom"]
        if (name := source.get("configMapRef", {}).get("name", "")).startswith("chat-env")
    ]
    if sustaining:
        assert manifest["metadata"]["labels"]["billing-bucket"] == "sustaining"
        assert chat_configs == ["chat-env", "chat-env-sustaining"]
        assert vertex_volume["secret"]["secretName"] == "vertex-key-sustaining"  # pragma: allowlist secret
        assert vertex_mount["subPath"] == "jotnar-vertex-sustaining.json"
    else:
        assert "billing-bucket" not in manifest["metadata"]["labels"]
        assert chat_configs == ["chat-env"]
        assert vertex_volume["secret"]["secretName"] == "vertex-key"  # pragma: allowlist secret
        assert vertex_mount["subPath"] == "jotnar-vertex-prod.json"
    assert worker["resources"]["requests"]["memory"] == "1536Mi"
    assert worker["resources"]["limits"]["memory"] == "3Gi"
    assert local_tools["resources"]["requests"]["memory"] == "512Mi"
    assert local_tools["resources"]["limits"]["memory"] == "1Gi"
    assert {mount["name"] for mount in local_tools["volumeMounts"]} == {"workspace", "rhel-config"}
    assert {"name": "temporal-tls", "mountPath": "/etc/temporal-tls", "readOnly": True} in worker[
        "volumeMounts"
    ]
    assert {"name": "YMIR_TRIAGE_LOCAL_TOOLS_URL", "value": "http://127.0.0.1:8001/invoke"} in worker["env"]
    assert gateway["resources"]["requests"]["memory"] == "1Gi"
    assert gateway["resources"]["limits"]["memory"] == "2Gi"
    for container in worker, local_tools, gateway:
        assert {"name": "workspace", "mountPath": "/git-repos"} in container["volumeMounts"]
        assert {"name": "DRY_RUN", "value": "true"} in container["env"]
    assert {"name": "MCP_GATEWAY_URL", "value": GATEWAY_URL} in worker["env"]
    assert {"name": "TEMPORAL_TASK_QUEUE", "value": pod.task_queue} in worker["env"]
    assert {"name": "MCP_BIND_HOST", "value": "127.0.0.1"} in gateway["env"]
    assert worker["readinessProbe"]["exec"]["command"][-1] == READY_FILE
    for sidecar, port in ((local_tools, 8001), (gateway, 8000)):
        probe = sidecar["readinessProbe"]
        assert probe["timeoutSeconds"] == 5
        assert probe["exec"]["command"] == ["/bin/bash", "-c", f"exec 3<>/dev/tcp/127.0.0.1/{port}"]
    assert {"name": "YMIR_TRIAGE_ISSUE", "value": pod.jira_issue} in worker["env"]
    assert worker["image"] == "beeai-agent:c10s"
    assert local_tools["image"] == worker["image"]
    assert worker["args"][-1] == "ymir.agents.triage.worker"


def test_shared_template_accepts_workflow_specific_settings():
    config = WorkerPodConfig(
        workflow="reproducer",
        module="fixture.worker",
        image="beeai-agent:c9s",
        deadline_seconds=5400,
        worker_env={"CONTAINER_VERSION": "c9s"},
        worker_resources={"requests": {"memory": "4Gi"}},
        gateway_env={"BUILD_BACKEND": "copr"},
        gateway_secrets=("testing-farm-env",),
    )
    backend = OpenShiftPodProvisioner("testing", POD_TEMPLATE, "temporal.testing:7233", "testing", config)
    pod = WorkerPod("ymir-reproducer-fixture", None, False)
    manifest = backend.manifest(pod)
    assert manifest["metadata"]["labels"] == {
        "app": "ymir-temporal-reproducer",
        "ymir-reproducer-execution": pod.name,
    }
    assert manifest["spec"]["activeDeadlineSeconds"] == 5400
    containers = {container["name"]: container for container in manifest["spec"]["containers"]}
    worker, gateway = containers["worker"], containers["gateway"]
    assert worker["image"] == "beeai-agent:c9s"
    assert worker["args"] == ["/usr/bin/python3", "-m", "fixture.worker"]
    assert worker["resources"] == config.worker_resources
    env = {entry["name"]: entry["value"] for entry in worker["env"]}
    assert env["CONTAINER_VERSION"] == "c9s"
    assert env["TEMPORAL_TASK_QUEUE"] == pod.task_queue and "YMIR_JIRA_ISSUE" not in env
    assert {"name": "BUILD_BACKEND", "value": "copr"} in gateway["env"]
    assert {"secretRef": {"name": "testing-farm-env"}} in gateway["envFrom"]
    assert {"secretRef": {"name": "testing-farm-env"}} not in worker["envFrom"]


@pytest.mark.asyncio
@pytest.mark.skipif(not ADDRESS, reason="Set TEMPORAL_TEST_ADDRESS to a local Temporal server")
@pytest.mark.parametrize(
    ("failure", "timeout_seconds"),
    [("startup", 10800), ("cancel", 10800), ("lost", 10800), ("capacity", 7200)],
)
async def test_provisioning_cleans_up_after_failure(failure, timeout_seconds, monkeypatch):
    monkeypatch.setenv("CHAT_MODEL", "test")
    monkeypatch.setenv("YMIR_TRIAGE_PROVISION_TIMEOUT_SECONDS", str(timeout_seconds))
    analysis_seconds = 3600 if failure == "capacity" else 2580
    monkeypatch.setenv("YMIR_TRIAGE_ANALYSIS_TIMEOUT_SECONDS", str(analysis_seconds))
    monkeypatch.delenv("CHAT_MODEL_TRIAGE", raising=False)
    created = asyncio.Event()
    started = []
    removed = []
    ready = False
    monkeypatch.setattr(temporal_worker_pods, "CAPACITY_RETRY_DELAY", timedelta(seconds=1))

    async def read_publication_inputs(request):
        return PublicationInputs([], "New", request.dry_run)

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_publication_inputs).once()

    class Backend:
        async def create(self, pod):
            started.append(pod)
            created.set()
            if failure == "capacity" and len(started) == 1:
                raise temporal_worker_pods._pod_capacity_unavailable("Waiting for OpenShift pod quota")

        async def ready(self, pod):
            nonlocal ready
            if failure == "startup":
                raise ApplicationError("Injected pod startup failure", non_retryable=True)
            if failure == "cancel":
                return False
            if ready:
                raise ApplicationError("Injected pod loss", non_retryable=True)
            ready = True
            return ready

        async def delete(self, pod):
            removed.append(pod)

    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    token = uuid4().hex[:12]
    queue = f"triage-control-test-{token}"
    intent = TriageIntent(f"RHEL-{int(token, 16)}", token, "discovery", dry_run=True)
    async with create_triage_control_worker(client, queue, Backend()):
        assert await submit_triage_intent(client, intent, task_queue=queue) == "accepted"
        handle = client.get_workflow_handle(triage_issue_workflow_id(intent.issue))
        await asyncio.wait_for(created.wait(), timeout=15)
        if failure == "cancel":
            await handle.cancel()
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle.result(), timeout=20)
        history = await handle.fetch_history()
    [pod] = removed
    assert started == [pod] * (2 if failure == "capacity" else 1)
    assert pod.dry_run and pod.jira_issue == intent.issue
    assert pod.deadline_seconds == timeout_seconds + analysis_seconds + 7 * 60
    scheduled = (
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    )
    activities = {event.activity_type.name: event for event in scheduled}
    activity_queues = {name: event.task_queue.name for name, event in activities.items()}
    provision = activities["provision_triage_pod"]
    assert provision.start_to_close_timeout.seconds == timeout_seconds
    assert provision.schedule_to_close_timeout.seconds == timeout_seconds
    assert activity_queues["provision_triage_pod"] == activity_queues["delete_triage_pod"] == queue
    if failure in {"lost", "capacity"}:
        assert activity_queues["watch_triage_pod"] == queue
        assert activities["watch_triage_pod"].start_to_close_timeout.seconds == analysis_seconds
        assert activity_queues["read_publication_inputs"] == pod.task_queue
    else:
        assert set(activity_queues) == {
            "prepare_triage_intent",
            "check_triage_intent",
            "provision_triage_pod",
            "delete_triage_pod",
        }


@pytest.mark.asyncio
@pytest.mark.skipif(not ADDRESS, reason="Set TEMPORAL_TEST_ADDRESS to a local Temporal server")
async def test_control_queue_serializes_pod_admission_without_redis(monkeypatch):
    monkeypatch.setenv("CHAT_MODEL", "test")
    monkeypatch.delenv("CHAT_MODEL_TRIAGE", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(temporal_worker_pods, "CAPACITY_RETRY_DELAY", timedelta(seconds=1))
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    second_entered = asyncio.Event()
    started = []

    async def read_publication_inputs(request):
        return PublicationInputs([], "New", request.dry_run)

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_publication_inputs).twice()

    class Backend:
        async def create(self, pod):
            started.append(pod.jira_issue)
            if len(started) == 1:
                first_entered.set()
                await release_first.wait()
            else:
                second_entered.set()

        async def ready(self, pod):
            raise ApplicationError("End test after creation", non_retryable=True)

        async def delete(self, pod):
            pass

    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    token = uuid4().hex
    queue = f"triage-control-test-{token}"
    issues = [f"RHEL-{int(token, 16)}", f"RHEL-{int(token, 16) + 1}"]
    intents = [TriageIntent(issue, token, "discovery", dry_run=True) for issue in issues]
    backend = Backend()
    async with create_triage_control_worker(client, queue, backend):
        handles = [client.get_workflow_handle(triage_issue_workflow_id(issue)) for issue in issues]
        try:
            assert await submit_triage_intent(client, intents[0], task_queue=queue) == "accepted"
            await asyncio.wait_for(first_entered.wait(), timeout=15)
            assert await submit_triage_intent(client, intents[1], task_queue=queue) == "accepted"

            async def wait_for_retry():
                while True:
                    description = await handles[1].describe()
                    if any(
                        pending.last_failure.application_failure_info.type == "WorkerPodCapacityUnavailable"
                        for pending in description.raw_description.pending_activities
                    ):
                        return
                    await asyncio.sleep(0.1)

            await asyncio.wait_for(wait_for_retry(), timeout=15)
            assert not second_entered.is_set()
            assert started == [issues[0]]
            release_first.set()
            await asyncio.wait_for(second_entered.wait(), timeout=15)
            assert started == issues
            for handle in handles:
                with pytest.raises(WorkflowFailureError):
                    await asyncio.wait_for(handle.result(), timeout=20)
        finally:
            release_first.set()
            for handle in handles:
                with suppress(RPCError):
                    await handle.terminate()
            with suppress(RPCError):
                await client.get_workflow_handle(f"triage-pod-admission/{queue}").terminate()


@pytest.mark.asyncio
async def test_openshift_create_timeout_leaves_claim_to_expire(monkeypatch):
    backend = OpenShiftTriagePodProvisioner(
        "testing", POD_TEMPLATE, "temporal:7233", "testing", TRIAGE_WORKER_POD
    )

    async def create(_pod):
        await asyncio.Event().wait()

    flexmock(backend).should_receive("create").replace_with(create).once()
    admission = flexmock()
    admission.should_receive("finish").never()
    monkeypatch.setattr(provisioning, "CREATE_ATTEMPT_TIMEOUT_SECONDS", 0.01)
    activities = provisioning.TriagePodActivities(backend, admission)

    with pytest.raises(TimeoutError):
        await activities._create_admitted_pod(WorkerPod("ymir-triage-fixture", "RHEL-1", True), "attempt")


@pytest.mark.asyncio
async def test_in_cluster_provisioner_deletes_only_the_observed_pod_uid():
    calls = []
    pod = WorkerPod("ymir-triage-fixture", "RHEL-987654", True)

    class API:
        state = None

        async def request(self, method, name="", body=None):
            calls.append((method, name, body))
            if method == "POST":
                self.state = body
                self.state["metadata"]["uid"] = "fixture-uid"
                self.state["status"] = {"conditions": [{"type": "Ready", "status": "True"}]}
            elif method == "DELETE":
                self.state = None
            return self.state

    backend = OpenShiftPodProvisioner(
        "testing",
        POD_TEMPLATE,
        "temporal.testing:7233",
        "testing",
        TRIAGE_WORKER_POD,
        api=API(),
    )
    await backend.create(pod)
    assert await backend.ready(pod)
    await backend.delete(pod)
    assert [method for method, _, _ in calls] == ["GET", "POST", "GET", "GET", "DELETE", "GET"]
    assert calls[-2] == ("DELETE", pod.name, {"preconditions": {"uid": "fixture-uid"}})


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured_limit", "limit"), [(None, 6), ("4", 4)])
async def test_openshift_provisioner_waits_for_a_live_pod_slot(monkeypatch, configured_limit, limit):
    class API:
        def __init__(self):
            self.pods = {}

        async def request(self, method, name="", body=None, *, label_selector=None):
            if label_selector:
                assert method == "GET" and label_selector == "app=ymir-temporal-triage"
                return {"items": list(self.pods.values())}
            if method == "POST":
                body["metadata"]["uid"] = uuid4().hex
                self.pods[body["metadata"]["name"]] = body
                return body
            if method == "DELETE":
                assert body == {"preconditions": {"uid": self.pods[name]["metadata"]["uid"]}}
                del self.pods[name]
            return self.pods.get(name)

    monkeypatch.delenv("REDIS_URL", raising=False)
    if configured_limit is None:
        monkeypatch.delenv("YMIR_TRIAGE_MAX_ACTIVE_PODS", raising=False)
    else:
        monkeypatch.setenv("YMIR_TRIAGE_MAX_ACTIVE_PODS", configured_limit)
    api = API()
    first, replacement = [
        OpenShiftPodProvisioner(
            "testing",
            POD_TEMPLATE,
            "temporal:7233",
            "testing",
            TRIAGE_WORKER_POD,
            api=api,
            max_active_pods=service._openshift_pod_limit(),
        )
        for _ in range(2)
    ]
    pods = [WorkerPod(f"ymir-triage-{i}", f"RHEL-{i}", True) for i in range(1, limit + 2)]
    for pod in pods[:-1]:
        await first.create(pod)
    with pytest.raises(ApplicationError, match=f"All {limit} execution pod slots") as failure:
        await replacement.create(pods[-1])
    assert not failure.value.non_retryable and failure.value.next_retry_delay
    await replacement.create(pods[0])
    assert len(api.pods) == limit

    await replacement.delete(pods[0])
    await replacement.create(pods[-1])
    assert set(api.pods) == {pod.name for pod in pods[1:]}


@pytest.mark.parametrize("value", ["0", "-1", "2.5", ""])
def test_invalid_openshift_pod_limit_is_rejected(monkeypatch, value):
    monkeypatch.setenv("YMIR_TRIAGE_MAX_ACTIVE_PODS", value)
    with pytest.raises(ValueError, match="YMIR_TRIAGE_MAX_ACTIVE_PODS"):
        service._openshift_pod_limit()
