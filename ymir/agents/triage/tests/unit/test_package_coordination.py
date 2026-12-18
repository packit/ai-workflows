from contextlib import asynccontextmanager
from hashlib import sha256

import pytest
from flexmock import flexmock

from ymir.agents.triage import package_coordination as coordination
from ymir.agents.triage import publication
from ymir.agents.triage.agent import TriageState
from ymir.agents.triage.analysis import TriageAnalysisRequest, TriageAnalysisResult
from ymir.common.constants import JiraLabels, RedisQueues
from ymir.common.models import RebuildData, Resolution, TriageOutputSchema


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency_available", [False, True])
async def test_release_publishes_postponement_before_labels_and_handoff(monkeypatch, dependency_available):
    monkeypatch.setenv("REDIS_URL", "redis://unused")
    issue, blocker = "RHEL-1", "RHEL-2"
    request = publication.TriagePublicationRequest(
        TriageAnalysisRequest(issue, {}, 1), "request", dry_run=False
    )
    state = TriageState(
        jira_issue=issue,
        target_branch="rhel-9.8.0",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                package="sample",
                jira_issue=issue,
                fix_version="rhel-9.8.z",
                dependency_issue=blocker,
                dependency_component="golang",
            ),
        ),
    )
    key = publication.package_stream(state)
    result = TriageAnalysisResult(state, follow_up_requested=True, coordination_workflow_id=key.workflow_id)
    original_handoff = publication._downstream_handoff(request, result)
    item = publication.CoordinatedTriage(key, request, state, [original_handoff])
    events = []
    receipts = {}

    @asynccontextmanager
    async def gateway(*_args):
        yield None

    async def read_buildroot(_state, _tools):
        return dependency_available, "buildroot"

    async def post_comment(_request, step, body):
        events.append(("comment", step, body))

    async def apply_labels(_request, add, _remove):
        events.append(("labels", add))

    async def enqueue(handoff):
        events.append(("handoff", handoff))
        receipts[handoff.receipt_key] = sha256(handoff.payload.encode()).hexdigest()

    async def mget(keys):
        return [receipts.get(key) for key in keys]

    @asynccontextmanager
    async def redis_client(_url):
        yield flexmock(mget=mget)

    flexmock(coordination).should_receive("_gateway").replace_with(gateway)
    flexmock(coordination).should_receive("read_rebuild_buildroot").replace_with(read_buildroot)
    flexmock(publication).should_receive("_post_comment").replace_with(post_comment)
    flexmock(coordination).should_receive("apply_triage_labels").replace_with(apply_labels)
    flexmock(coordination).should_receive("enqueue_triage_handoff").replace_with(enqueue)
    flexmock(coordination).should_receive("redis_client").replace_with(redis_client)

    await publication.publish_triage_finding(request, result, item.handoffs)
    planned = await coordination._postpone_rebuild(item)
    release = coordination.PlannedRelease(planned.handoffs)
    controller = coordination.PackageStreamActivities(None, "test")
    await controller.release_batch_item(controller.startup_id, planned, release)
    await controller.release_batch_item(controller.startup_id, planned, release)

    assert events[0][:2] == ("comment", "finding")
    assert f"*Dependency Issue*: {blocker}" in events[0][2]
    assert "*Blockers*:" not in events[0][2]
    if dependency_available:
        assert [event[0] for event in events] == ["comment", "labels", "handoff"]
        assert JiraLabels.TRIAGED_REBUILD.value in events[1][1]
        assert events[2][1] == original_handoff
    else:
        assert [event[0] for event in events] == ["comment", "comment", "labels", "handoff"]
        assert events[1][1] != events[0][1]
        assert f"*Blockers*: {blocker}" in events[1][2]
        assert f"*Waiting for*:\n* {blocker}" in events[1][2]
        assert JiraLabels.YMIR_POSTPONED_DEPENDENCY.value in events[2][1]
        assert events[3][1].destination == RedisQueues.POSTPONED_LIST.value
