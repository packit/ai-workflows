"""Exercise the triage administration commands."""

import json
from argparse import Namespace

import pytest
from flexmock import flexmock

from ymir.agents.triage import admin as admin
from ymir.agents.triage import ingress as ingress
from ymir.agents.triage.analysis import TriageAnalysisRequest
from ymir.agents.triage.client import TriageIntent
from ymir.agents.triage.coordination_ownership import coordination_wait_label
from ymir.agents.triage.package_coordination import WAITING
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
@pytest.mark.parametrize("status", ["admitted", "skipped", "failed"])
async def test_admin_outputs_structured_admission_outcome(status, capsys):
    client = object()

    async def connect():
        return client

    async def admit(connection, intent, *, receipt_workflow_id):
        assert connection is client
        assert intent.issue == "RHEL-1" and intent.request_id == "retry-id"
        request = TriagePublicationRequest(TriageAnalysisRequest("RHEL-1", {}, 1), "retry-id", dry_run=False)
        assert receipt_workflow_id == request.receipt_workflow_id()
        return {"status": status, "detail": "fixture"}

    flexmock(admin).should_receive("connect_triage_ingress").replace_with(connect).once()
    flexmock(admin).should_receive("submit_triage_admission").replace_with(admit).once()
    await admin.main(
        Namespace(
            command="submit",
            issue="RHEL-1",
            request_id="retry-id",
            dry_run=False,
            user_triggered=False,
            force_cve_triage=False,
            triage_only=False,
            wait=False,
            wait_for_admission=True,
            json=True,
            retry_errored=False,
            bucket="standard",
        )
    )
    assert json.loads(capsys.readouterr().out) == {"status": status, "detail": "fixture"}


@pytest.mark.asyncio
@pytest.mark.parametrize("has_error_label", [True, False])
async def test_retry_errored_requires_jira_marker_and_clears_it_when_admitted(has_error_label):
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
            assert marker in remove
        else:
            assert add == remove == []

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs)
    flexmock(ingress).should_receive("apply_triage_labels").replace_with(edit_labels).once()
    skipped = await ingress.check_triage_intent(request, intent)
    assert (skipped is None) == has_error_label
    await ingress.begin_triage_intent(request, intent, skipped is not None)


@pytest.mark.asyncio
async def test_admitted_retry_clears_stale_results_but_preserves_active_and_unclaimed_labels():
    issue = "RHEL-1"
    stale = [JiraLabels.TRIAGED_BACKPORT.value, JiraLabels.TRIAGE_ERRORED.value, "ymir_old_result"]
    preserved = [
        "maintainer-label",
        "sustaining",
        WAITING,
        JiraLabels.TRIAGE_ONLY.value,
        JiraLabels.TODO.value,
        JiraLabels.TODO_TRIAGE.value,
        JiraLabels.CONSOLIDATE_BASE.value,
        JiraLabels.CONSOLIDATE_NEXT.value,
        "ymir_backport_in_progress",
    ]
    labels = stale + preserved + [JiraLabels.RETRY_NEEDED.value]
    intent = TriageIntent(issue, "retry", "retry", dry_run=False, retry_label=JiraLabels.RETRY_NEEDED.value)
    request = TriagePublicationRequest(TriageAnalysisRequest(issue, {}, 1), "retry", dry_run=False)

    async def read_inputs(_request):
        return PublicationInputs(labels, "New", False)

    async def edit_labels(_request, add, remove):
        assert add == [JiraLabels.TRIAGE_IN_PROGRESS.value]
        assert set(stale) <= set(remove)
        assert JiraLabels.RETRY_NEEDED.value in remove
        assert not set(preserved).intersection(remove)

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs).once()
    flexmock(ingress).should_receive("apply_triage_labels").replace_with(edit_labels).once()
    await ingress.begin_triage_intent(request, intent, skipped=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("current_event", ["claimed-event", "different-event", None])
async def test_only_matching_manual_trigger_is_consumed_and_clears_triage_only(current_event):
    issue = "RHEL-1"
    todo = JiraLabels.TODO.value
    marker = JiraLabels.TRIAGE_ONLY.value
    labels = [todo, JiraLabels.TODO_TRIAGE.value, marker, JiraLabels.TRIAGED_REBASE.value, WAITING]
    intent = TriageIntent(issue, "manual", "user", dry_run=False, triggers={todo: "claimed-event"})
    request = TriagePublicationRequest(TriageAnalysisRequest(issue, {}, 1), "manual", dry_run=False)

    async def read_inputs(_request):
        return PublicationInputs(labels, "New", False)

    async def edit_labels(_request, add, remove):
        assert add == [JiraLabels.TRIAGE_IN_PROGRESS.value]
        assert JiraLabels.TRIAGED_REBASE.value in remove
        assert (todo in remove) == (current_event == "claimed-event")
        assert (marker in remove) == (current_event == "claimed-event")
        assert JiraLabels.TODO_TRIAGE.value not in remove
        assert WAITING not in remove

    fetcher = flexmock()
    fetcher.should_receive("authorized_trigger_event").with_args(issue, todo).and_return(current_event).once()
    flexmock(ingress).should_receive("JiraIssueFetcher").and_return(fetcher).once()
    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs).once()
    flexmock(ingress).should_receive("apply_triage_labels").replace_with(edit_labels).once()
    await ingress.begin_triage_intent(request, intent, skipped=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("current_event", ["1", "changed", None])
async def test_triage_only_marker_is_set_only_for_claimed_trigger(current_event):
    issue = "RHEL-1"
    label = JiraLabels.TODO_TRIAGE.value
    intent = TriageIntent(
        issue, "manual-triage", "user", dry_run=False, triage_only=True, triggers={label: "1"}
    )
    request = TriagePublicationRequest(TriageAnalysisRequest(issue, {}, 1), intent.request_id, dry_run=False)

    async def read_inputs(_request):
        return PublicationInputs([label, JiraLabels.TODO.value, "ymir_old_result"], "New", False)

    async def edit_labels(_request, add, remove):
        assert JiraLabels.TRIAGE_IN_PROGRESS.value in add
        assert (JiraLabels.TRIAGE_ONLY.value in add) == (current_event == "1")
        assert (label in remove) == (current_event == "1")
        assert "ymir_old_result" in remove
        assert JiraLabels.TODO.value not in remove

    fetcher = flexmock()
    fetcher.should_receive("authorized_trigger_event").with_args(issue, label).and_return(
        current_event
    ).once()
    flexmock(ingress).should_receive("JiraIssueFetcher").and_return(fetcher).once()
    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs).once()
    flexmock(ingress).should_receive("apply_triage_labels").replace_with(edit_labels).once()
    await ingress.begin_triage_intent(request, intent, skipped=False)


@pytest.mark.asyncio
async def test_recovery_consumes_waiting_marker_but_keeps_other_active_labels():
    issue = "RHEL-1"
    finding_id = "original"
    intent = TriageIntent(
        issue,
        "coordination-recovery:fixture",
        "retry",
        dry_run=False,
        retry_label=WAITING,
        recovery_finding_id=finding_id,
    )
    request = TriagePublicationRequest(TriageAnalysisRequest(issue, {}, 1), intent.request_id, dry_run=False)
    labels = [
        WAITING,
        JiraLabels.RETRY_NEEDED.value,
        coordination_wait_label(issue, finding_id),
        "ymir_backport_in_progress",
        "ymir_old_result",
    ]

    async def read_inputs(_request):
        return PublicationInputs(labels, "New", False)

    async def edit_labels(publication_request, add, remove):
        assert publication_request is request
        assert add == [JiraLabels.TRIAGE_IN_PROGRESS.value]
        assert set(remove) == {WAITING, JiraLabels.RETRY_NEEDED.value, "ymir_old_result"}

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs).once()
    flexmock(ingress).should_receive("apply_triage_labels").replace_with(edit_labels).once()
    await ingress.begin_triage_intent(request, intent, skipped=False)


@pytest.mark.asyncio
async def test_rejected_intent_does_not_clear_previous_finding():
    issue = "RHEL-1"
    prior = JiraLabels.TRIAGED_BACKPORT.value
    intent = TriageIntent(issue, "skipped", "user", dry_run=False)
    request = TriagePublicationRequest(TriageAnalysisRequest(issue, {}, 1), "skipped", dry_run=False)

    async def read_inputs(_request):
        return PublicationInputs([prior], "Done", False)

    async def edit_labels(_request, add, remove):
        assert not add
        assert prior not in remove

    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs)
    flexmock(ingress).should_receive("apply_triage_labels").replace_with(edit_labels).once()
    assert await ingress.check_triage_intent(request, intent) is not None
    await ingress.begin_triage_intent(request, intent, skipped=True)
