import json
import subprocess
import sys

import pytest
import requests
from flexmock import flexmock

from openshift.scripts import error_list


def _entry(error_id: int, issue: str) -> str:
    return json.dumps(
        {
            "error_id": error_id,
            "timestamp": "2025-01-01T00:00:00",
            "queue": "triage_queue",
            "task": {"metadata": {"issue": issue}, "attempts": 3},
            "error": {"jira_issue": issue, "details": f"boom {issue}"},
        }
    )


def _dump(*entries: str) -> bytes:
    lines = [f"{i}) {json.dumps(e)}" for i, e in enumerate(entries, start=1)]
    return ("\n".join(lines) + "\n").encode()


def _run_main(monkeypatch, capsys, blob: bytes, *argv: str) -> dict:
    stdin = flexmock(buffer=flexmock(read=lambda: blob))
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "argv", ["error_list.py", "--file", "-", "--json", *argv])
    error_list.main()
    return json.loads(capsys.readouterr().out)


def test_drop_closed_keeps_open_and_unknown_issues() -> None:
    entries = [{"issue": "RHEL-1"}, {"issue": "RHEL-2"}, {"issue": "RHEL-3"}, {"issue": "?"}]

    info = {
        "RHEL-1": {"status": "done", "components": ["openssl"]},
        "RHEL-2": {"status": "indeterminate", "components": []},
    }
    kept, closed = error_list.drop_closed(entries, info)

    assert [e["issue"] for e in kept] == ["RHEL-2", "RHEL-3", "?"]
    assert [e["issue"] for e in closed] == ["RHEL-1"]


def test_main_hides_closed_issues_by_default(monkeypatch, capsys) -> None:
    flexmock(error_list).should_receive("fetch_issue_info").with_args(
        ["RHEL-1", "RHEL-2"], "mcp-gateway"
    ).and_return(
        {
            "RHEL-1": {"status": "done", "components": ["openssl"]},
            "RHEL-2": {"status": "new", "components": ["kernel"]},
        }
    ).once()

    out = _run_main(monkeypatch, capsys, _dump(_entry(2, "RHEL-2"), _entry(1, "RHEL-1")))

    assert [e["issue"] for e in out["entries"]] == ["RHEL-2"]
    assert out["entries"][0]["components"] == ["kernel"]
    assert out["hidden_closed"] == 1


def test_main_include_closed_skips_lookup(monkeypatch, capsys) -> None:
    flexmock(error_list).should_receive("fetch_issue_info").never()

    out = _run_main(monkeypatch, capsys, _dump(_entry(2, "RHEL-2"), _entry(1, "RHEL-1")), "--include-closed")

    assert [e["issue"] for e in out["entries"]] == ["RHEL-2", "RHEL-1"]
    assert out["hidden_closed"] == 0
    assert all("components" not in e for e in out["entries"])


def test_main_shows_everything_when_lookup_fails(monkeypatch, capsys) -> None:
    flexmock(error_list).should_receive("fetch_issue_info").and_return(None).once()

    out = _run_main(monkeypatch, capsys, _dump(_entry(1, "RHEL-1")))

    assert [e["issue"] for e in out["entries"]] == ["RHEL-1"]
    assert out["hidden_closed"] == 0


def test_fetch_issue_info_skips_gateway_without_keys() -> None:
    flexmock(subprocess).should_receive("run").never()
    assert error_list.fetch_issue_info([], "mcp-gateway") == {}


@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("ok", {"RHEL-1": {"status": "done", "components": ["openssl"]}}),
        ("exit", None),
        ("timeout", None),
        ("garbage", None),
    ],
)
def test_fetch_issue_info_via_gateway(outcome, expected) -> None:
    call = (
        flexmock(subprocess)
        .should_receive("run")
        .with_args(
            ["oc", "exec", "-i", "deployment/mcp-gateway", "--", "python3", "-", '["RHEL-1"]'],
            input=error_list._FETCH_ISSUE_INFO_PYTHON.encode(),
            capture_output=True,
            timeout=120,
        )
        .once()
    )
    if outcome == "timeout":
        call.and_raise(subprocess.TimeoutExpired("oc", 120))
    elif outcome == "exit":
        call.and_return(subprocess.CompletedProcess([], 1, b"", b"HTTP 401"))
    elif outcome == "garbage":
        call.and_return(subprocess.CompletedProcess([], 0, b"not json", b""))
    else:
        call.and_return(
            subprocess.CompletedProcess([], 0, b'{"RHEL-1": {"status": "done", "components": ["openssl"]}}', b"")
        )

    assert error_list.fetch_issue_info(["RHEL-1"], "mcp-gateway") == expected


def test_remote_status_lookup_batches_and_reports_categories(monkeypatch, capsys) -> None:
    monkeypatch.setenv("JIRA_URL", "https://jira.example/")
    monkeypatch.setenv("JIRA_EMAIL", "test@example.com")
    monkeypatch.setenv("JIRA_TOKEN", "test-token")
    keys = [f"RHEL-{i}" for i in range(150)]
    monkeypatch.setattr(sys, "argv", ["-", json.dumps(keys)])

    def response(issues):
        resp = flexmock()
        resp.should_receive("raise_for_status").once()
        resp.should_receive("json").and_return({"issues": issues})
        return resp

    first = response(
        [
            {
                "key": "RHEL-0",
                "fields": {
                    "status": {"statusCategory": {"key": "done"}},
                    "components": [{"name": "openssl"}],
                },
            }
        ]
    )
    second = response(
        [
            {
                "key": "RHEL-149",
                "fields": {"status": {"statusCategory": {"key": "new"}}, "components": []},
            }
        ]
    )
    flexmock(requests).should_receive("post").with_args(
        "https://jira.example/rest/api/3/issue/bulkfetch",
        json={"issueIdsOrKeys": keys[:100], "fields": ["status", "components"]},
        headers=dict,
        timeout=60,
    ).and_return(first).once()
    flexmock(requests).should_receive("post").with_args(
        "https://jira.example/rest/api/3/issue/bulkfetch",
        json={"issueIdsOrKeys": keys[100:], "fields": ["status", "components"]},
        headers=dict,
        timeout=60,
    ).and_return(second).once()

    exec(error_list._FETCH_ISSUE_INFO_PYTHON, {})  # noqa: S102 - exercise the shipped gateway script

    assert json.loads(capsys.readouterr().out) == {
        "RHEL-0": {"status": "done", "components": ["openssl"]},
        "RHEL-149": {"status": "new", "components": []},
    }
