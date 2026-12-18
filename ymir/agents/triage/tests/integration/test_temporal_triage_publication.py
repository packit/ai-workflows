"""Exercise write recovery with a scripted agent, mock Jira, Temporal, and Valkey."""

import asyncio
import json
import os
import socket
from collections import Counter
from datetime import timedelta
from uuid import uuid4

import pytest
import uvicorn
from flexmock import flexmock
from mcp.server.fastmcp import FastMCP
from pydantic_ai.durable_exec.temporal import PydanticAIPlugin
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ApplicationError

from ymir.agents.triage import coordination_findings
from ymir.agents.triage import ingress as ingress
from ymir.agents.triage import package_coordination as coordination
from ymir.agents.triage import publication as publication
from ymir.agents.triage.client import TriageIntent, submit_triage_intent, triage_issue_workflow_id
from ymir.agents.triage.ingress import TriageIngressWorkflow, prepare_triage_intent
from ymir.agents.triage.worker import create_analysis_worker, create_triage_control_worker
from ymir.common.base_utils import fix_await, redis_client
from ymir.common.constants import JiraLabels, RedisQueues
from ymir.common.models import Resolution, Task, TriageEligibility

ADDRESS = os.getenv("TEMPORAL_TEST_ADDRESS")
REDIS_URL = os.getenv("TEMPORAL_TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(
    not ADDRESS or not REDIS_URL,
    reason="Set TEMPORAL_TEST_ADDRESS and TEMPORAL_TEST_REDIS_URL to test servers",
)
ISSUE = "RHEL-904001"
FIX_QUEUE = RedisQueues.REBASE_QUEUE_C9S_TODO.value


@pytest.mark.asyncio
async def test_publication_recovers_accepted_writes(monkeypatch, tmp_path):
    # TEMPORAL_TEST_REDIS_URL must point to a disposable instance because
    # this exercises the actual consumer queue names.
    monkeypatch.setattr(coordination, "SIBLING_WINDOW", timedelta(seconds=1))
    monkeypatch.setenv("REDIS_URL", REDIS_URL)
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("JIRA_DRY_RUN", "false")
    monkeypatch.setenv("CHAT_MODEL", "test")
    monkeypatch.delenv("CHAT_MODEL_TRIAGE", raising=False)
    monkeypatch.setenv("AUTO_CHAIN", "true")
    monkeypatch.setenv("TRIAGE_ENQUEUE_REPRODUCER", "false")
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))
    config = tmp_path / "rhel-config.json"
    config.write_text(json.dumps({"current_y_streams": {"9": "rhel-9.9"}, "current_z_streams": {}}))
    monkeypatch.setenv("RHEL_CONFIG_PATH", str(config))

    labels = {"fixture-label"}
    comments = {}
    jira_fields = {}
    accepted = Counter()
    attempts = Counter()
    popped = []
    model_calls = []
    eligibility_calls = []
    eligibility = {"is_cve": False, "eligibility": TriageEligibility.IMMEDIATELY.value, "reason": "Fixture"}
    blocked_requests = set()
    coordination_runs = {}
    allow_coordination = asyncio.Event()
    model_started = asyncio.Event()
    continue_first_model = asyncio.Event()
    continue_preview_model = asyncio.Event()
    gateway = FastMCP("Temporal publication fixtures")

    @gateway.tool()
    def check_cve_triage_eligibility(issue_key: str) -> dict:
        eligibility_calls.append(issue_key)
        return eligibility

    @gateway.tool()
    def get_jira_details(issue_key: str) -> dict:
        assert issue_key == ISSUE
        return {
            "key": ISSUE,
            "fields": {
                "summary": "nginx maintenance fixture",
                "status": {"name": "New"},
                "labels": sorted(labels),
                "fixVersions": [{"name": "rhel-9.9"}],
            },
        }

    async def jira_get(path, params=None):
        if path == "myself":
            return {"accountId": "triage-bot"}
        if path == f"issue/{ISSUE}":
            return get_jira_details(ISSUE)
        assert path == f"issue/{ISSUE}/comment"
        records = [{"body": body, "author": {"accountId": "triage-bot"}} for body in comments.values()]
        return {"comments": records, "startAt": 0, "total": len(records)}

    async def load_findings(_jql):
        await allow_coordination.wait()
        return []

    @gateway.tool()
    def verify_issue_author(issue_key: str) -> bool:
        assert issue_key == ISSUE
        return True

    @gateway.tool()
    def find_jira_comment_operation(issue_key: str, operation_id: str) -> dict:
        attempts[operation_id] += 1
        return {"exists": operation_id in comments}

    @gateway.tool()
    def add_jira_comment(issue_key: str, comment: str, private: bool) -> str:
        assert issue_key == ISSUE and private
        marker = next(line for line in comment.splitlines() if line.startswith("Ymir operation: "))
        operation_id = marker.removeprefix("Ymir operation: ")
        accepted[operation_id] += 1
        comments[operation_id] = comment
        raise TimeoutError("Injected loss of the Jira comment response")

    @gateway.tool()
    def set_jira_fields(issue_key: str, severity: str | None = None) -> str:
        assert issue_key == ISSUE and severity == "Moderate"
        attempts["fields"] += 1
        if "severity" not in jira_fields:
            jira_fields["severity"] = severity
            accepted["fields"] += 1
            raise TimeoutError("Injected loss of the Jira field response")
        return "No fields needed updating"

    @gateway.tool()
    def edit_jira_labels(issue_key: str, labels_to_add: list[str], labels_to_remove: list[str]) -> str:
        assert issue_key == ISSUE
        attempts["labels"] += 1
        labels.update(labels_to_add)
        labels.difference_update(labels_to_remove)
        raise TimeoutError("Injected loss of the Jira label response")

    async def model_response(messages, info):
        if len(model_calls) == 2:
            await continue_preview_model.wait()
        model_calls.append(info)
        if len(model_calls) == 1:
            model_started.set()
            await continue_first_model.wait()
        proposal = next(
            (part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)), None
        )
        if proposal is None:
            assert "set_jira_fields" in {tool.name for tool in info.function_tools}
            return ModelResponse(
                [ToolCallPart("set_jira_fields", {"issue_key": ISSUE, "severity": "Moderate"})]
            )
        assert proposal.content == {"issue_key": ISSUE, "severity": "Moderate"}
        return ModelResponse(
            [
                TextPart(
                    json.dumps(
                        {
                            "resolution": "rebase",
                            "data": {
                                "package": "nginx",
                                "version": "1.2.3",
                                "justification": "Fixture fix",
                                "jira_issue": ISSUE,
                                "fix_version": "rhel-9.9",
                            },
                        }
                    )
                )
            ]
        )

    actual_enqueue = publication._enqueue_with_receipt

    async def enqueue_then_lose_response(item):
        if item.destination == RedisQueues.POSTPONED_LIST.value:
            return await actual_enqueue(item)
        attempts[item.operation_id] += 1
        written = await actual_enqueue(item)
        if written == 1:
            async with redis_client(REDIS_URL) as redis:
                popped.append(Task.model_validate_json(await fix_await(redis.rpop(item.destination))))
            raise TimeoutError("Injected loss of the Redis response after the consumer took the task")
        assert written == 0
        return written

    flexmock(publication).should_receive("_enqueue_with_receipt").replace_with(enqueue_then_lose_response)
    flexmock(coordination).should_receive("jira_api_get").replace_with(jira_get)
    flexmock(coordination_findings).should_receive("_search_members").replace_with(load_findings)
    flexmock(coordination_findings).should_receive("jira_api_get").replace_with(jira_get)
    trigger_events = {JiraLabels.TODO_TRIAGE.value: "triage-event", JiraLabels.TODO.value: "full-event"}

    def authorized_trigger_event(issue, label):
        assert issue == ISSUE
        return trigger_events[label]

    fetcher = flexmock(authorized_trigger_event=authorized_trigger_event)
    flexmock(ingress).should_receive("JiraIssueFetcher").and_return(fetcher)
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    actual_update = client.start_update_with_start_workflow

    async def start_update(*args, **kwargs):
        if args[0] != coordination.PackageStreamWorkflow.collect:
            return await actual_update(*args, **kwargs)
        item = kwargs["args"][0]
        if item.request.request_id in blocked_requests:
            raise ApplicationError("Injected terminal coordination submission failure", non_retryable=True)
        handle = await actual_update(*args, **kwargs)
        coordination_runs[item.request.request_id] = client.get_workflow_handle(item.key.workflow_id)
        return handle

    flexmock(client).should_receive("start_update_with_start_workflow").replace_with(start_update)
    queue = f"triage-publication-test-{uuid4().hex}"
    issue_handle = client.get_workflow_handle_for(TriageIngressWorkflow.run, triage_issue_workflow_id(ISSUE))
    first = TriageIntent(ISSUE, uuid4().hex, "user", dry_run=False)
    preview = TriageIntent(ISSUE, uuid4().hex, "user", dry_run=True)
    triage_trigger = JiraLabels.TODO_TRIAGE.value
    triage_only = TriageIntent(
        ISSUE,
        uuid4().hex,
        "user",
        dry_run=False,
        triage_only=True,
        triggers={triage_trigger: trigger_events[triage_trigger]},
    )
    first_request = await prepare_triage_intent(first)
    triage_only_request = await prepare_triage_intent(triage_only)

    class TestPods:
        def __init__(self):
            self.workers = {}

        async def create(self, pod):
            worker = await create_analysis_worker(client, pod.task_queue, FunctionModel(model_response))
            await worker.__aenter__()
            self.workers[pod.name] = worker

        async def ready(self, pod):
            return pod.name in self.workers

        async def delete(self, pod):
            if worker := self.workers.pop(pod.name, None):
                await worker.__aexit__(None, None, None)

    async def submit(intent, *, wait=True):
        return await asyncio.wait_for(
            submit_triage_intent(client, intent, task_queue=queue, wait=wait, retain_result=True), 25
        )

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        monkeypatch.setenv("MCP_GATEWAY_URL", f"http://{host}:{port}/sse")
        server = uvicorn.Server(uvicorn.Config(gateway.sse_app(), log_level="warning"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with create_triage_control_worker(client, queue, TestPods()):
                assert await submit(first, wait=False) == "accepted"
                await asyncio.wait_for(model_started.wait(), timeout=15)
                run_id = (await issue_handle.describe()).run_id
                run = client.get_workflow_handle_for(
                    TriageIngressWorkflow.run, issue_handle.id, run_id=run_id
                )
                assert await submit(preview, wait=False) == "accepted"
                assert (await issue_handle.describe()).run_id == run_id
                assert len(model_calls) == 1
                continue_first_model.set()
                update = run.get_update_handle(first.update_id, result_type=dict)
                result = await asyncio.wait_for(update.result(), timeout=20)
                assert result["status"] == "completed"
                assert result["output"]["resolution"] == Resolution.REBASE.value
                assert len(model_calls) == 2
                assert attempts["fields"] == 2 and accepted["fields"] == 1
                assert attempts["labels"] == 2
                assert labels == {"fixture-label"}
                finding = comments[first_request.operation_id("finding")]
                assert '"coordination_workflow_id":' in finding
                assert '"coordination":' in finding
                assert '"coordination_data_zlib":' not in finding
                assert not popped
                allow_coordination.set()
                await asyncio.wait_for(coordination_runs[first.request_id].result(), timeout=20)
                assert labels == {"fixture-label", JiraLabels.TRIAGED_REBASE.value}
                # The coordinator reconciles the accepted handoff from its receipt.
                assert attempts[first_request.operation_id(f"handoff:{FIX_QUEUE}")] == 1
                assert len(popped) == 1
                assert popped[0].user_triggered is True
                assert popped[0].metadata["jira_issue"] == ISSUE
                assert popped[0].metadata["target_branch"] == "c9s"
                assert accepted[first_request.operation_id("acknowledgement")] == 1
                assert accepted[first_request.operation_id("finding")] == 1
                assert '"mode": "full"' in comments[first_request.operation_id("acknowledgement")]
                assert '"planned_follow_up": ["rebase"]' in comments[first_request.operation_id("finding")]

                assert await submit(first) == result
                assert len(model_calls) == 2

                continue_preview_model.set()
                outcomes = await asyncio.wait_for(run.result(), timeout=20)
                assert [outcome.status for outcome in outcomes] == ["completed", "completed"]
                preview_result = outcomes[1].preview
                assert preview_result.dry_run and preview_result.destinations == [FIX_QUEUE]
                assert len(comments) == 2 and len(popped) == 1
                assert attempts["fields"] == 2 and attempts["labels"] == 3

                labels.add(triage_trigger)
                later_result = await submit(triage_only)
                assert later_result["status"] == "completed"
                await asyncio.wait_for(issue_handle.result(), timeout=20)
                assert (
                    '"mode": "triage-only"' in comments[triage_only_request.operation_id("acknowledgement")]
                )
                assert accepted[triage_only_request.operation_id("finding")] == 1
                assert labels == {
                    "fixture-label",
                    JiraLabels.TRIAGE_ONLY.value,
                    JiraLabels.TRIAGED_DEFERRED_REBASE.value,
                }
                assert len(popped) == 1 and len(model_calls) == 6
                assert (await submit(first))["status"] == "duplicate"
                await asyncio.wait_for(issue_handle.result(), timeout=20)
                assert len(model_calls) == 6

                full_trigger = JiraLabels.TODO.value
                labels.add(full_trigger)
                blocked = TriageIntent(
                    ISSUE,
                    uuid4().hex,
                    "user",
                    dry_run=False,
                    triggers={full_trigger: trigger_events[full_trigger]},
                )
                blocked_request = await prepare_triage_intent(blocked)
                blocked_requests.add(blocked.request_id)
                assert (await submit(blocked))["status"] == "failed"
                with pytest.raises(WorkflowFailureError) as failure:
                    await asyncio.wait_for(issue_handle.result(), timeout=20)
                assert "Injected terminal coordination submission failure" in str(
                    failure.value.cause.cause.cause
                )
                assert len(model_calls) == 8 and len(popped) == 1
                assert JiraLabels.TRIAGE_ONLY.value not in labels
                assert '"mode": "full"' in comments[blocked_request.operation_id("acknowledgement")]
                assert accepted[blocked_request.operation_id("finding")] == 1

                coordinator_count = len(coordination_runs)
                monkeypatch.setenv("AUTO_CHAIN", "false")
                eligibility.update(is_cve=False, eligibility=TriageEligibility.IMMEDIATELY.value)
                labels.clear()
                no_chain = TriageIntent(ISSUE, uuid4().hex, "user", dry_run=False)
                no_chain_request = await prepare_triage_intent(no_chain)
                result = await submit(no_chain)
                assert result["status"] == "completed"
                assert result["output"]["resolution"] == Resolution.REBASE.value
                await asyncio.wait_for(issue_handle.result(), timeout=20)
                assert len(coordination_runs) == coordinator_count
                finding = comments[no_chain_request.operation_id("finding")]
                assert '"follow_up_requested": false' in finding
                assert '"planned_follow_up": []' in finding

            async with redis_client(REDIS_URL) as redis:
                assert await fix_await(redis.llen(FIX_QUEUE)) == 0
        finally:
            server.should_exit = True
            await serving
