import pytest
from flexmock import flexmock

from ymir.agents.triage import ingress
from ymir.agents.triage.client import TriageBucket, TriageIntent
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
        bucket=TriageBucket.SUSTAINING,
    )
    request = await ingress.prepare_triage_intent(intent)

    async def read_inputs(_request):
        return PublicationInputs([ingress.WAITING], "New", True)

    async def account(_path):
        return {"accountId": "bot"}

    async def findings(issue, account_id):
        assert issue == "RHEL-1" and account_id == "bot"
        return [{"bucket": "sustaining", "coordination_workflow_id": "package-stream/fixture"}]

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs).once()
    flexmock(ingress).should_receive("jira_api_get").replace_with(account).once()
    flexmock(ingress).should_receive("_triage_findings").replace_with(findings).once()
    assert await ingress.check_triage_intent(request, intent) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.parametrize("owner", ["original", "newer", None])
async def test_recovery_admits_only_current_versioned_owner(monkeypatch, waiting, owner):
    monkeypatch.setenv("CHAT_MODEL", "gemini-2.5-pro")
    intent = TriageIntent("RHEL-1", "coordination-recovery:fixture", "retry", retry_label=ingress.WAITING)
    request = await ingress.prepare_triage_intent(intent)

    async def read_inputs(_request):
        return PublicationInputs([ingress.WAITING] if waiting else [], "New", True)

    async def account(_path):
        return {"accountId": "bot"}

    async def findings(_issue, _account_id):
        return [{"coordination_owner": True, "request_id": "original", "coordination_workflow_id": "stream"}]

    async def owners(issues):
        assert issues == ["RHEL-1"]
        return {"RHEL-1": owner} if owner else {}

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs)
    flexmock(ingress).should_receive("jira_api_get").replace_with(account)
    flexmock(ingress).should_receive("_triage_findings").replace_with(findings)
    flexmock(ingress).should_receive("read_coordination_owners").replace_with(owners)
    result = await ingress.check_triage_intent(request, intent)
    assert (result is None) == (owner == "original")
