from datetime import timedelta

import pytest
from flexmock import flexmock

from ymir.agents.triage import ingress
from ymir.agents.triage.client import TriageBucket, TriageIntent
from ymir.agents.triage.publication import PublicationInputs
from ymir.common.constants import SUSTAINING_LABEL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setting", "provision_seconds", "analysis_seconds"),
    [(None, 10800, 2580), ("7200", 7200, 7200)],
)
async def test_triage_request_captures_configured_timeouts(
    monkeypatch, setting, provision_seconds, analysis_seconds
):
    monkeypatch.setenv("CHAT_MODEL", "gemini-2.5-pro")
    provision_env = "YMIR_TRIAGE_PROVISION_TIMEOUT_SECONDS"
    analysis_env = "YMIR_TRIAGE_ANALYSIS_TIMEOUT_SECONDS"
    if setting is None:
        monkeypatch.delenv(provision_env, raising=False)
        monkeypatch.delenv(analysis_env, raising=False)
    else:
        monkeypatch.setenv(provision_env, setting)
        monkeypatch.setenv(analysis_env, setting)
    request = await ingress.prepare_triage_intent(TriageIntent("RHEL-1", "fixture", "user"))
    assert request.provision_timeout == timedelta(seconds=provision_seconds)
    assert request.analysis_timeout == timedelta(seconds=analysis_seconds)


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
    expected = None if matched else ingress.TriageSkipReason.BUCKET_MISMATCH
    assert await ingress.check_triage_intent(request, intent) == expected


@pytest.mark.asyncio
async def test_retry_requires_current_retry_label(monkeypatch):
    monkeypatch.setenv("CHAT_MODEL", "gemini-2.5-pro")
    intent = TriageIntent("RHEL-1", "fixture", "retry", retry_label="ymir_retry_needed")
    request = await ingress.prepare_triage_intent(intent)

    async def read_inputs(_request):
        return PublicationInputs([], "New", True)

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs).once()
    assert (
        await ingress.check_triage_intent(request, intent)
        == "Issue no longer has the retry or stale work label."
    )


@pytest.mark.asyncio
async def test_discovery_skips_pending_finding_but_explicit_request_runs(monkeypatch):
    monkeypatch.setenv("CHAT_MODEL", "gemini-2.5-pro")

    async def read_inputs(_request):
        return PublicationInputs([], "New", False)

    async def pending(issue, labels):
        assert issue == "RHEL-1" and labels == []
        return True

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs)
    flexmock(ingress).should_receive("has_pending_finding").replace_with(pending).once()
    for triggered_by, expected in (
        ("discovery", "Issue already has a pending package-stream finding."),
        ("user", None),
    ):
        intent = TriageIntent("RHEL-1", "fixture", triggered_by, dry_run=False)
        request = await ingress.prepare_triage_intent(intent)
        assert await ingress.check_triage_intent(request, intent) == expected
