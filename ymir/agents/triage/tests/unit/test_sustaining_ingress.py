import pytest
from flexmock import flexmock

from ymir.agents.triage import ingress
from ymir.agents.triage.client import TriageBucket, TriageIntent
from ymir.agents.triage.coordination_ownership import coordination_wait_label
from ymir.agents.triage.publication import PublicationInputs
from ymir.common.constants import SUSTAINING_LABEL


@pytest.mark.asyncio
@pytest.mark.parametrize("bucket", list(TriageBucket))
@pytest.mark.parametrize("sustaining_label", [False, True])
async def test_triage_bucket_checks_jira_and_sets_reproducer_policy(monkeypatch, bucket, sustaining_label):
    monkeypatch.setenv("CHAT_MODEL", "gemini-2.5-pro")
    monkeypatch.setenv("TRIAGE_ENQUEUE_REPRODUCER", "true")
    intent = TriageIntent("RHEL-1", "fixture", "user", bucket=bucket)
    request = await ingress.prepare_triage_intent(intent)
    assert request.analysis.bucket == bucket
    assert request.enqueue_reproducer is (bucket == TriageBucket.STANDARD)

    async def read_inputs(_request):
        return PublicationInputs([SUSTAINING_LABEL] if sustaining_label else [], "New", True)

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs).once()
    matched = sustaining_label == (bucket == TriageBucket.SUSTAINING)
    expected = None if matched else ingress.BUCKET_MISMATCH
    assert await ingress.check_triage_intent(request, intent) == expected


@pytest.mark.asyncio
async def test_coordination_recovery_uses_the_recorded_bucket_after_a_label_change(monkeypatch):
    monkeypatch.setenv("CHAT_MODEL", "gemini-2.5-pro")
    intent = TriageIntent(
        "RHEL-1",
        "coordination-recovery:fixture",
        "retry",
        retry_label=ingress.WAITING,
        recovery_finding_id="original",
        bucket=TriageBucket.SUSTAINING,
    )
    request = await ingress.prepare_triage_intent(intent)

    async def read_inputs(_request):
        return PublicationInputs([ingress.WAITING], "New", True)

    async def account(_path):
        return {"accountId": "bot"}

    async def findings(issue, account_id):
        assert issue == "RHEL-1" and account_id == "bot"
        return [
            {
                "request_id": "original",
                "bucket": "sustaining",
                "coordination_workflow_id": "package-stream/fixture",
            }
        ]

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs).once()
    flexmock(ingress).should_receive("jira_api_get").replace_with(account).once()
    flexmock(ingress).should_receive("_triage_findings").replace_with(findings).once()
    assert await ingress.check_triage_intent(request, intent) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_id", ["original", "newer", None])
@pytest.mark.parametrize("finding_id", ["original", "newer", None])
async def test_recovery_admits_only_inspected_pending_finding(monkeypatch, pending_id, finding_id):
    monkeypatch.setenv("CHAT_MODEL", "gemini-2.5-pro")
    intent = TriageIntent(
        "RHEL-1",
        "coordination-recovery:fixture",
        "retry",
        retry_label=ingress.WAITING,
        recovery_finding_id="original",
    )
    request = await ingress.prepare_triage_intent(intent)

    async def read_inputs(_request):
        labels = [coordination_wait_label("RHEL-1", pending_id)] if pending_id else []
        return PublicationInputs(labels, "New", True)

    async def account(_path):
        return {"accountId": "bot"}

    async def findings(_issue, _account_id):
        return [{"coordination_owner": True, "request_id": finding_id, "coordination_workflow_id": "stream"}]

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs)
    flexmock(ingress).should_receive("jira_api_get").replace_with(account)
    flexmock(ingress).should_receive("_triage_findings").replace_with(findings)
    result = await ingress.check_triage_intent(request, intent)
    assert (result is None) == (pending_id == finding_id == "original")


@pytest.mark.asyncio
@pytest.mark.parametrize("finding_id", [None, "original"])
async def test_recovery_without_finding_identity_is_rejected(monkeypatch, finding_id):
    monkeypatch.setenv("CHAT_MODEL", "gemini-2.5-pro")
    intent = TriageIntent("RHEL-1", "coordination-recovery:fixture", "retry", retry_label=ingress.WAITING)
    request = await ingress.prepare_triage_intent(intent)

    async def read_inputs(_request):
        return PublicationInputs([ingress.WAITING], "New", True)

    async def account(_path):
        return {"accountId": "bot"}

    async def findings(_issue, _account_id):
        return [{"request_id": finding_id, "coordination_workflow_id": "stream"}]

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs)
    flexmock(ingress).should_receive("jira_api_get").replace_with(account)
    flexmock(ingress).should_receive("_triage_findings").replace_with(findings)
    assert await ingress.check_triage_intent(request, intent) is not None
