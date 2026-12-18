import json
import subprocess
import sys

import pytest
import requests
from flexmock import flexmock

from openshift.scripts import requeue_error
from openshift.scripts.requeue_error import (
    _labels_to_clear,
    _workflow_from_queue,
    prepare_requeue_task,
)
from ymir.common.models import Task


@pytest.mark.parametrize("source_queue", ["backport_queue_c9s", "backport_queue_c9s_todo"])
def test_prepare_requeue_task_defaults_to_priority_queue_without_maintainer_feedback(source_queue) -> None:
    task = {"metadata": {"issue": "RHEL-1"}, "attempts": 3, "user_triggered": True}

    queue, task_json = prepare_requeue_task(task, source_queue, user_triggered=False)

    assert queue == "backport_queue_c9s_todo"
    assert json.loads(task_json) == {
        "metadata": {"issue": "RHEL-1"},
        "attempts": 0,
        "user_triggered": False,
    }
    restored = Task.model_validate_json(task_json)
    assert restored.user_triggered is False


def test_prepare_requeue_task_uses_priority_queue_when_requested() -> None:
    task = {"attempts": 2, "user_triggered": False}

    queue, task_json = prepare_requeue_task(task, "backport_queue_c10s", user_triggered=True)

    assert queue == "backport_queue_c10s_todo"
    assert json.loads(task_json) == {
        "attempts": 0,
        "user_triggered": True,
    }


@pytest.mark.parametrize(
    "labels,target_labels",
    [
        ([], '["ymir_triage_errored"]'),
        (["maintainer"], '["ymir_triage_errored"]'),
        (
            ["ymir_triage_errored", "maintainer", "ymir_todo"],
            '["ymir_triage_errored", "ymir_triaged"]',
        ),
    ],
)
def test_remote_cleanup_removes_only_targeted_labels(monkeypatch, labels, target_labels) -> None:
    monkeypatch.setenv("JIRA_URL", "https://jira.example/")
    monkeypatch.setenv("JIRA_EMAIL", "test@example.com")
    monkeypatch.setenv("JIRA_TOKEN", "test-token")
    monkeypatch.setattr(sys, "argv", ["-", "RHEL-1", target_labels])
    response = flexmock()
    response.should_receive("raise_for_status").once()
    response.should_receive("json").and_return({"fields": {"labels": labels}})
    flexmock(requests).should_receive("get").with_args(
        "https://jira.example/rest/api/3/issue/RHEL-1",
        params={"fields": "labels"},
        headers=dict,
        timeout=30,
    ).and_return(response).once()
    targets = set(json.loads(target_labels))
    removals = [{"remove": label} for label in labels if label in targets]
    if removals:
        updated = flexmock()
        updated.should_receive("raise_for_status").once()
        flexmock(requests).should_receive("put").with_args(
            "https://jira.example/rest/api/3/issue/RHEL-1",
            json={"update": {"labels": removals}},
            headers=dict,
            timeout=30,
        ).and_return(updated).once()
    else:
        flexmock(requests).should_receive("put").never()

    exec(requeue_error._CLEAR_YMIR_LABELS_PYTHON, {})  # noqa: S102 - exercise the shipped gateway script


@pytest.mark.parametrize("failure", ["fetch", "update"])
def test_remote_cleanup_propagates_jira_failure(monkeypatch, failure) -> None:
    monkeypatch.setenv("JIRA_URL", "https://jira.example")
    monkeypatch.setenv("JIRA_EMAIL", "test@example.com")
    monkeypatch.setenv("JIRA_TOKEN", "test-token")
    monkeypatch.setattr(sys, "argv", ["-", "RHEL-1", '["ymir_triage_errored"]'])
    fetched = flexmock()
    flexmock(requests).should_receive("get").and_return(fetched)
    if failure == "fetch":
        fetched.should_receive("raise_for_status").and_raise(requests.HTTPError)
        flexmock(requests).should_receive("put").never()
    else:
        fetched.should_receive("raise_for_status")
        fetched.should_receive("json").and_return({"fields": {"labels": ["ymir_triage_errored"]}})
        updated = flexmock()
        flexmock(requests).should_receive("put").and_return(updated)
        updated.should_receive("raise_for_status").and_raise(requests.HTTPError)

    with pytest.raises(requests.HTTPError):
        exec(requeue_error._CLEAR_YMIR_LABELS_PYTHON, {})  # noqa: S102 - exercise the shipped gateway script


@pytest.mark.parametrize("failure", [None, "exit", "timeout", "os"])
def test_clear_ymir_labels_runs_in_gateway(failure) -> None:
    target_labels = {"ymir_triage_errored", "ymir_triaged"}
    labels_json = json.dumps(sorted(target_labels))
    call = (
        flexmock(subprocess)
        .should_receive("run")
        .with_args(
            ["oc", "exec", "-i", "deployment/mcp-gateway", "--", "python3", "-", "RHEL-1", labels_json],
            input=requeue_error._CLEAR_YMIR_LABELS_PYTHON.encode(),
            capture_output=True,
            timeout=90,
        )
        .once()
    )
    if failure == "timeout":
        call.and_raise(subprocess.TimeoutExpired("oc", 90))
    elif failure == "os":
        call.and_raise(OSError("oc unavailable"))
    else:
        call.and_return(subprocess.CompletedProcess([], 1 if failure else 0, b"", b"gateway err"))
    if failure:
        with pytest.raises(SystemExit, match="labels"):
            requeue_error.clear_ymir_labels("RHEL-1", "mcp-gateway", target_labels)
    else:
        requeue_error.clear_ymir_labels("RHEL-1", "mcp-gateway", target_labels)


def test_clear_ymir_labels_skips_when_no_labels() -> None:
    flexmock(subprocess).should_receive("run").never()
    requeue_error.clear_ymir_labels("RHEL-1", "mcp-gateway", set())


def test_clear_ymir_labels_includes_stderr_on_failure() -> None:
    flexmock(subprocess).should_receive("run").and_return(
        subprocess.CompletedProcess([], 1, b"", b"HTTP 403 Forbidden")
    )
    with pytest.raises(SystemExit, match="HTTP 403 Forbidden"):
        requeue_error.clear_ymir_labels("RHEL-1", "mcp-gateway", {"ymir_triage_errored"})


@pytest.mark.parametrize("mode", ["success", "dry-run", "cleanup-failed", "missing-issue"])
def test_main_clears_labels_before_requeue(monkeypatch, capsys, mode) -> None:
    monkeypatch.setattr(
        sys, "argv", ["requeue_error.py", "42"] + (["--dry-run"] if mode == "dry-run" else [])
    )
    entry = {"queue": "backport_queue", "task": {"metadata": {"issue": "RHEL-1"}, "attempts": 3}}
    if mode == "missing-issue":
        entry["task"]["metadata"] = {}
    flexmock(requeue_error).should_receive("fetch_via_oc").and_return("blob")
    flexmock(requeue_error).should_receive("find_entry").and_return(("raw", entry))
    cleanup = flexmock(requeue_error).should_receive("clear_ymir_labels")
    enqueue = flexmock(requeue_error).should_receive("atomic_requeue")
    if mode in ("dry-run", "missing-issue"):
        cleanup.never()
        enqueue.never()
    elif mode == "cleanup-failed":
        cleanup.with_args("RHEL-1", "mcp-gateway", set).and_raise(SystemExit, "cleanup failed").once()
        enqueue.never()
    else:
        cleanup.with_args("RHEL-1", "mcp-gateway", set).once().ordered()
        enqueue.with_args("valkey", "error_list", "backport_queue_todo", "raw", str, 42).and_return(
            1
        ).once().ordered()
    if mode in ("cleanup-failed", "missing-issue"):
        with pytest.raises(SystemExit):
            requeue_error.main()
    else:
        requeue_error.main()
        if mode == "dry-run":
            out = capsys.readouterr().out
            assert "workflow-specific ymir labels" in out
            assert "RHEL-1" in out


@pytest.mark.parametrize(
    "queue,expected_workflow",
    [
        ("triage_queue", "triage"),
        ("triage_queue_todo", "triage"),
        ("triage_queue_delayed", "triage"),
        ("rebase_queue_c9s", "rebase"),
        ("rebase_queue_c10s_todo", "rebase"),
        ("backport_queue_c9s", "backport"),
        ("backport_queue_c10s_todo", "backport"),
        ("rebuild_queue_c9s", "rebuild"),
        ("rebuild_queue_c10s_todo", "rebuild"),
        ("reproducer_queue", "reproducer"),
        ("reproducer_queue_todo", "reproducer"),
        ("merge_consolidation_queue", "rebase"),
        ("unknown_queue", ""),
    ],
)
def test_workflow_from_queue(queue, expected_workflow) -> None:
    assert _workflow_from_queue(queue) == expected_workflow


def test_labels_to_clear_backport_is_scoped() -> None:
    backport_labels = _labels_to_clear("backport_queue_c9s")
    assert "ymir_backported" in backport_labels
    assert "ymir_backport_errored" in backport_labels
    assert "ymir_triage_errored" not in backport_labels
    assert "ymir_todo" not in backport_labels
    assert "ymir_reproducer_created" not in backport_labels


def test_labels_to_clear_returns_empty_for_unknown_queue() -> None:
    assert _labels_to_clear("unknown_queue") == set()


@pytest.mark.parametrize("mode", ["success", "failed", "dry-run", "remove-failed"])
@pytest.mark.parametrize("queue", ["triage_queue", "triage_queue_todo", "triage_queue_delayed"])
def test_historical_triage_submits_before_removing_record(monkeypatch, mode, queue):
    monkeypatch.setattr(
        sys,
        "argv",
        ["requeue_error.py", "42", "--user-triggered"] + (["--dry-run"] if mode == "dry-run" else []),
    )
    entry = {
        "queue": queue,
        "task": {"metadata": {"issue": "RHEL-1", "force_cve_triage": True}, "triage_only": True},
    }
    flexmock(requeue_error).should_receive("fetch_via_oc").and_return("blob")
    flexmock(requeue_error).should_receive("find_entry").and_return(("raw", entry))
    flexmock(requeue_error).should_receive("clear_ymir_labels").never()
    flexmock(requeue_error).should_receive("atomic_requeue").never()
    submit = flexmock(requeue_error).should_receive("submit_triage")
    remove = flexmock(requeue_error).should_receive("remove_entry")
    if mode == "dry-run":
        submit.never()
        remove.never()
    elif mode == "failed":
        submit.and_raise(SystemExit, "submission failed").once()
        remove.never()
    else:
        submit.with_args("triage-controller", "RHEL-1", str, True, True, True).once().ordered()
        remove.with_args("valkey", "error_list", "raw", 42).and_return(
            0 if mode == "remove-failed" else 1
        ).once().ordered()
    if mode in ("failed", "remove-failed"):
        with pytest.raises(SystemExit):
            requeue_error.main()
    else:
        requeue_error.main()


def test_triage_submission_uses_stable_request_id_and_flags():
    cmd = [
        "oc",
        "exec",
        "deployment/triage-controller",
        "--",
        "python3",
        "-m",
        "ymir.agents.triage.admin",
        "submit",
        "RHEL-1",
        "--request-id",
        "error-list:123",
        "--wait-for-admission",
        "--json",
        "--user-triggered",
        "--triage-only",
        "--force-cve-triage",
    ]
    flexmock(subprocess).should_receive("run").with_args(cmd, capture_output=True, timeout=90).and_return(
        subprocess.CompletedProcess(cmd, 0, b'{"status":"admitted"}', b"")
    ).once()
    requeue_error.submit_triage("triage-controller", "RHEL-1", "error-list:123", True, True, True)


def test_triage_submission_passes_sustaining_bucket():
    captured = []

    def run(cmd, **_kwargs):
        captured.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, b'{"status":"admitted"}', b"")

    flexmock(subprocess).should_receive("run").replace_with(run).once()
    requeue_error.submit_triage("triage-controller", "RHEL-1", "id", False, False, False, "sustaining")
    assert captured[-2:] == ["--bucket", "sustaining"]


@pytest.mark.parametrize("queue", ["triage_queue_sustaining", "triage_queue_sustaining_todo"])
def test_historical_sustaining_queue_retries_in_same_bucket(monkeypatch, queue):
    monkeypatch.setattr(sys, "argv", ["requeue_error.py", "42"])
    entry = {"queue": queue, "task": {"metadata": {"issue": "RHEL-1"}}}
    flexmock(requeue_error).should_receive("fetch_via_oc").and_return("blob")
    flexmock(requeue_error).should_receive("find_entry").and_return(("raw", entry))
    flexmock(requeue_error).should_receive("submit_triage").with_args(
        "triage-controller", "RHEL-1", str, False, False, False, bucket="sustaining"
    ).once()
    flexmock(requeue_error).should_receive("remove_entry").and_return(1).once()
    requeue_error.main()


def test_triage_request_id_is_stable_and_scoped():
    assert requeue_error.triage_request_id("error_list", "raw", 42) == requeue_error.triage_request_id(
        "error_list", "raw", 42
    )
    assert requeue_error.triage_request_id("error_list", "raw", 42) != requeue_error.triage_request_id(
        "error_list", "other", 42
    )
    assert requeue_error.triage_request_id("error_list", "raw", 42, "standard") != (
        requeue_error.triage_request_id("error_list", "raw", 42, "sustaining")
    )
    assert requeue_error.triage_request_id("error_list", "raw", 42, generation=0) != (
        requeue_error.triage_request_id("error_list", "raw", 42, generation=1)
    )


@pytest.mark.parametrize("response", [b'{"status":"skipped","detail":"bucket mismatch"}', b"{}", b"bad"])
def test_triage_submission_retains_record_for_skipped_or_invalid_admission(response):
    flexmock(subprocess).should_receive("run").and_return(
        subprocess.CompletedProcess([], 0, response, b"")
    ).once()
    with pytest.raises(SystemExit, match="error entry retained"):
        requeue_error.submit_triage("triage-controller", "RHEL-1", "id", False, False, False)


def test_skipped_historical_triage_does_not_remove_entry(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["requeue_error.py", "42"])
    entry = {"queue": "triage_queue", "task": {"metadata": {"issue": "RHEL-1"}}}
    flexmock(requeue_error).should_receive("fetch_via_oc").and_return("blob")
    flexmock(requeue_error).should_receive("find_entry").and_return(("raw", entry))
    flexmock(requeue_error).should_receive("remove_entry").never()
    flexmock(subprocess).should_receive("run").and_return(
        subprocess.CompletedProcess([], 0, b'{"status":"skipped","detail":"bucket mismatch"}', b"")
    ).once()
    with pytest.raises(SystemExit, match=r"bucket mismatch.*error entry retained"):
        requeue_error.main()
