import json

import pytest
from flexmock import flexmock

from ymir.agents.triage import coordination_findings as findings
from ymir.agents.triage import publication
from ymir.agents.triage.agent import TriageState, _build_reproducer_input
from ymir.agents.triage.analysis import TriageAnalysisRequest, TriageAnalysisResult
from ymir.agents.triage.client import TriageBucket
from ymir.agents.triage.publication import TriagePublicationRequest, package_stream
from ymir.common.constants import JiraLabels
from ymir.common.models import RebaseData, RebuildData, Resolution, TriageOutputSchema


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", [Resolution.REBASE, Resolution.REBUILD])
async def test_structured_finding_preserves_handoff_payloads(resolution):
    issue = "RHEL-2"
    fields = {
        "package": "sample",
        "jira_issue": issue,
        "fix_version": "rhel-9.8.z",
        "triage_summary": "Preserve the investigation for downstream agents.",
    }
    if resolution == Resolution.REBASE:
        data = RebaseData(**fields, version="2")
    else:
        data = RebuildData(**fields, dependency_issue="RHEL-3", dependency_component="golang", side_tag="tag")
    state = TriageState(
        jira_issue=issue,
        target_branch="stream-module-1-rhel-9.8.0",
        dist_git_namespace="rhel",
        raw_downstream_component="module:1/sample",
        target_branch_exists=True,
        triage_result=TriageOutputSchema(resolution=resolution, data=data),
    )
    key = package_stream(state)
    request = TriagePublicationRequest(
        TriageAnalysisRequest(
            issue, {}, 1, user_triggered=True, bucket=TriageBucket.SUSTAINING, config_override={"test": True}
        ),
        "request",
        dry_run=False,
    )
    result = TriageAnalysisResult(state, follow_up_requested=True, coordination_workflow_id=key.workflow_id)
    original = [publication._downstream_handoff(request, result)]
    if resolution == Resolution.REBASE:
        original.append(publication._reproducer_handoff(request, _build_reproducer_input(state)))
    comments = []

    async def post_comment(_request, step, body):
        assert step == "finding"
        comments.append(body)

    flexmock(publication).should_receive("_post_comment").replace_with(post_comment).once()
    await publication.publish_triage_finding(request, result, original)
    record = json.loads(findings._JIRA_RECORD.search(comments[0]).group(1))
    assert "coordination_data_zlib" not in record
    assert record["coordination"]["state"] == {
        "raw_downstream_component": "module:1/sample",
        "target_branch_exists": True,
    }

    restored_request, restored_state, restored_handoffs = findings._restore_coordination(record)
    assert restored_state == state
    assert package_stream(restored_state) == key
    assert restored_request.analysis.config_override == request.analysis.config_override
    assert restored_request.analysis.user_triggered == request.analysis.user_triggered
    assert restored_request.analysis.bucket == request.analysis.bucket
    assert restored_handoffs == original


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
        TriageAnalysisRequest(
            "RHEL-2", {}, 0, user_triggered=True, follow_up_requested=True, bucket=TriageBucket.SUSTAINING
        ),
        "request",
        dry_run=False,
    )
    result = TriageAnalysisResult(state, follow_up_requested=True, coordination_workflow_id=key.workflow_id)
    handoff = publication._downstream_handoff(request, result)
    comments = []

    async def post_comment(_request, _step, body):
        comments.append(body)

    flexmock(publication).should_receive("_post_comment").replace_with(post_comment).once()
    await publication.publish_triage_finding(request, result, [handoff])
    record = json.loads(findings._JIRA_RECORD.search(comments[0]).group(1))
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

    latest_fields = {
        "labels": ["SecurityTracking", "sustaining", JiraLabels.APPLICABILITY_CONFIDENCE_HIGH.value],
        "status": {"name": "New"},
        "fixVersions": [{"name": "rhel-9.8.z"}],
    }

    async def get(path, params=None):
        if path == "myself":
            return {"accountId": "bot"}
        assert path == "issue/RHEL-2"
        return {"fields": latest_fields}

    async def read(issue, _account):
        assert issue == "RHEL-2"
        return [(record, None)]

    flexmock(findings).should_receive("_search_members").replace_with(search)
    flexmock(findings).should_receive("jira_api_get").replace_with(get)
    flexmock(findings).should_receive("_triage_finding_records").replace_with(read)
    result = (await findings.load_coordination_snapshot(key, "RHEL-1")).findings
    assert len(result) == 1
    assert result[0].request == request
    assert result[0].handoffs == [handoff]
    assert result[0].state == state

    async def recover(workflow_id=key.workflow_id, bucket=TriageBucket.SUSTAINING):
        return await findings.load_sponsored_sibling_finding(state.jira_issue, workflow_id, bucket)

    assert await recover() == result[0]
    assert await recover(workflow_id="another-stream") is None
    assert await recover(bucket=TriageBucket.STANDARD) is None
    latest_fields["fixVersions"] = [{"name": "rhel-9.7.z"}]
    assert await recover() is None
    latest_fields["fixVersions"] = [{"name": "rhel-9.8.z"}]
    latest_fields["labels"].append(JiraLabels.TRIAGED_REBASE.value)
    assert await recover() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"coordination_workflow_id": "workflow", "coordination": {}}, True),
        ({"coordination_workflow_id": "workflow"}, False),
        ({"coordination_workflow_id": "workflow", "coordination": "invalid"}, False),
    ],
)
async def test_pending_finding_requires_structured_coordination(record, expected):
    async def get(_path):
        return {"accountId": "bot"}

    async def read(_issue, _account):
        return [record]

    flexmock(findings).should_receive("jira_api_get").replace_with(get)
    flexmock(findings).should_receive("_triage_findings").replace_with(read)
    assert await findings.has_pending_finding("RHEL-2", []) is expected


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


@pytest.mark.asyncio
async def test_snapshot_discovers_only_untriaged_siblings_without_pending_findings():
    state = TriageState(
        jira_issue="RHEL-1",
        target_branch="rhel-9.8.0",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBASE,
            data=RebaseData(package="sample", jira_issue="RHEL-1", fix_version="rhel-9.8.z", version="2"),
        ),
    )
    key = package_stream(state)
    members = [
        findings.JiraMember("RHEL-2", ["SecurityTracking"], "New", ["rhel-9.8.z"]),
        findings.JiraMember("RHEL-3", ["SecurityTracking", "ymir_custom"], "New", ["rhel-9.8.z"]),
        findings.JiraMember("RHEL-4", ["SecurityTracking"], "Planning", ["rhel-9.8.z"]),
        findings.JiraMember("RHEL-5", ["SecurityTracking"], "Done", ["rhel-9.8.z"]),
        findings.JiraMember("RHEL-6", ["SecurityTracking"], "New", ["rhel-9.7.z"]),
        findings.JiraMember(
            "RHEL-7",
            ["SecurityTracking", "sustaining", JiraLabels.TRIAGE_IN_PROGRESS.value],
            "New",
            ["rhel-9.8.z"],
        ),
        findings.JiraMember("RHEL-8", ["SecurityTracking"], "New", ["rhel-9.8.z"]),
    ]

    async def search(_jql):
        return members

    async def get(_path):
        return {"accountId": "bot"}

    async def read(issue, _account):
        assert issue != "RHEL-7"  # A still-running triage may already have an old finding.
        if issue == "RHEL-4":
            return [({"coordination_workflow_id": key.workflow_id}, "2020-01-01T00:00:00Z")]
        if issue == "RHEL-8":
            return [({"request_id": "finished"}, "2020-01-01T00:00:00Z")]
        return []

    flexmock(findings).should_receive("_search_members").replace_with(search)
    flexmock(findings).should_receive("jira_api_get").replace_with(get)
    flexmock(findings).should_receive("_triage_finding_records").replace_with(read)
    snapshot = await findings.load_coordination_snapshot(key, "RHEL-1", 123)
    assert snapshot.findings == []
    assert snapshot.candidates == [
        findings.SiblingCandidate("RHEL-2", TriageBucket.STANDARD),
        findings.SiblingCandidate("RHEL-7", TriageBucket.SUSTAINING),
    ]
