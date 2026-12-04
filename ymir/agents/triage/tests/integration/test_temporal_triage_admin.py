"""Exercise the triage administration commands."""

import json
from argparse import Namespace

import pytest
from flexmock import flexmock

from ymir.agents.triage import admin as admin
from ymir.agents.triage import ingress as ingress
from ymir.agents.triage.analysis import TriageAnalysisRequest
from ymir.agents.triage.client import TriageIntent
from ymir.agents.triage.publication import PublicationInputs, TriagePublicationRequest
from ymir.common.constants import JiraLabels


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_triggered", "triggered_by"), [(False, "retry"), (True, "user")])
@pytest.mark.parametrize("retry_errored", [False, True])
async def test_submit_uses_requested_triage_policy(user_triggered, triggered_by, retry_errored):
    client = object()

    async def connect():
        return client

    async def submit(connection, intent, *, wait, retain_result):
        assert connection is client and wait and retain_result
        assert intent.triggered_by == triggered_by
        assert intent.bucket == "sustaining"
        assert intent.retry_label == (JiraLabels.TRIAGE_ERRORED.value if retry_errored else None)
        return "accepted"

    flexmock(admin).should_receive("connect_triage_ingress").replace_with(connect).once()
    flexmock(admin).should_receive("submit_triage_intent").replace_with(submit).once()

    await admin.main(
        Namespace(
            command="submit",
            issue="RHEL-1",
            request_id="fixture",
            dry_run=True,
            user_triggered=user_triggered,
            force_cve_triage=False,
            triage_only=False,
            wait=True,
            retry_errored=retry_errored,
            bucket="sustaining",
        )
    )


@pytest.mark.asyncio
async def test_recover_coordination_uses_configured_control_queue(monkeypatch, capsys):
    monkeypatch.setenv("TEMPORAL_TRIAGE_CONTROL_QUEUE", "recovery-queue")
    client = object()

    async def connect():
        return client

    async def recover(recovery_client, queue):
        assert recovery_client is client
        assert queue == "recovery-queue"
        return {"RHEL-1": "accepted"}

    flexmock(admin).should_receive("connect_triage_ingress").replace_with(connect).once()
    flexmock(admin).should_receive("recover_package_coordination").replace_with(recover).once()

    await admin.main(Namespace(command="recover-coordination"))

    assert json.loads(capsys.readouterr().out) == {"RHEL-1": "accepted"}


@pytest.mark.asyncio
@pytest.mark.parametrize("has_error_label", [True, False])
async def test_retry_errored_requires_jira_marker_and_preserves_it_until_publication(has_error_label):
    issue = "RHEL-1"
    marker = JiraLabels.TRIAGE_ERRORED.value
    intent = TriageIntent(issue, "fixture", "retry", dry_run=False, retry_label=marker)
    request = TriagePublicationRequest(TriageAnalysisRequest(issue, {}, 1), "fixture", dry_run=False)

    async def read_inputs(publication_request):
        assert publication_request == request
        return PublicationInputs([marker] if has_error_label else [], "New", False)

    async def edit_labels(publication_request, add, remove):
        assert publication_request == request
        if has_error_label:
            assert add == [JiraLabels.TRIAGE_IN_PROGRESS.value]
            assert remove == [JiraLabels.RETRY_NEEDED.value]
        else:
            assert add == remove == []

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs).once()
    flexmock(ingress).should_receive("apply_triage_labels").replace_with(edit_labels).once()
    skipped = await ingress.check_triage_intent(request, intent)
    assert (skipped is None) == has_error_label
    await ingress.begin_triage_intent(request, intent, skipped is not None)
