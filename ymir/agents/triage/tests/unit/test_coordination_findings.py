import base64
import json
import zlib
from dataclasses import asdict

import pytest
from flexmock import flexmock

from ymir.agents.triage import coordination_findings as findings
from ymir.agents.triage.agent import TriageState
from ymir.agents.triage.analysis import TriageAnalysisRequest
from ymir.agents.triage.client import TriageBucket
from ymir.agents.triage.publication import RedisHandoff, TriagePublicationRequest, package_stream
from ymir.common.constants import JiraLabels
from ymir.common.models import RebaseData, Resolution, TriageOutputSchema


@pytest.mark.asyncio
async def test_reuses_only_latest_safe_matching_finding():
    state = TriageState(
        jira_issue="RHEL-2",
        target_branch="rhel-9.8.0",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBASE,
            data=RebaseData(package="sample", jira_issue="RHEL-2", fix_version="rhel-9.8.z", version="2"),
        ),
    )
    key = package_stream(state)
    request = TriagePublicationRequest(
        TriageAnalysisRequest("RHEL-2", {}, 1, user_triggered=True, bucket=TriageBucket.SUSTAINING),
        "request",
        dry_run=False,
    )
    handoff = RedisHandoff("queue", "operation", "payload", "rebase")
    record = {
        "request_id": "request",
        "coordination_workflow_id": key.workflow_id,
        "coordination_data_zlib": base64.b64encode(
            zlib.compress(
                json.dumps(
                    {
                        "request": asdict(request),
                        "state": state.model_dump(mode="json"),
                        "handoffs": [asdict(handoff)],
                    }
                ).encode()
            )
        ).decode(),
    }
    members = [
        findings.JiraMember("RHEL-2", ["SecurityTracking"], "New", ["rhel-9.8.z"]),
        findings.JiraMember(
            "RHEL-3", ["SecurityTracking", JiraLabels.TRIAGED_REBASE.value], "New", ["rhel-9.8.z"]
        ),
        findings.JiraMember("RHEL-4", ["SecurityTracking", "ymir_rebase_in_progress"], "New", ["rhel-9.8.z"]),
        findings.JiraMember("RHEL-5", ["SecurityTracking"], "New", ["rhel-9.7.z"]),
    ]

    async def search(_jql):
        return members

    async def get(_path):
        return {"accountId": "bot"}

    async def read(issue, _account, _not_before):
        assert issue == "RHEL-2"
        return [record]

    flexmock(findings).should_receive("_search_members").replace_with(search)
    flexmock(findings).should_receive("jira_api_get").replace_with(get)
    flexmock(findings).should_receive("_triage_findings").replace_with(read)
    result = await findings.load_reusable_findings(key, "RHEL-1")
    assert len(result) == 1
    assert result[0].request == request
    assert result[0].handoffs == [handoff]
    assert result[0].state == state


@pytest.mark.asyncio
async def test_latest_bot_finding_must_be_after_window():
    async def get(_path, params):
        return {
            "startAt": 0,
            "total": 2,
            "comments": [
                {
                    "author": {"accountId": "bot"},
                    "created": "2026-01-01T00:00:00.000+0000",
                    "body": '{code:json}{"schema": 1, "kind": "triage-finding", "request_id": "old"}{code}',
                },
                {
                    "author": {"accountId": "other"},
                    "created": "2026-01-02T00:00:00.000+0000",
                    "body": '{code:json}{"schema": 1, "kind": "triage-finding", "request_id": "new"}{code}',
                },
            ],
        }

    flexmock(findings).should_receive("jira_api_get").replace_with(get)
    assert (await findings._triage_findings("RHEL-2", "bot"))[0]["request_id"] == "old"
    assert await findings._triage_findings("RHEL-2", "bot", 1767312000) == []
