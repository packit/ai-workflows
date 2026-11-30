import json
import subprocess
import sys

import pytest
import requests
from flexmock import flexmock

from openshift.scripts import error_list, jira_issue_info
from openshift.scripts.error_list import ErrorEntry, ErrorListReport, JiraEnricher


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


def test_error_entry_from_element_parses_wrapper_metadata() -> None:
    entry = ErrorEntry.from_element(_entry(7, "RHEL-42"))

    assert entry.issue == "RHEL-42"
    assert entry.reason == "boom RHEL-42"
    assert entry.parsed
    assert entry.error_id == 7
    assert entry.timestamp == "2025-01-01T00:00:00"
    assert entry.requeueable
    assert entry.components is None


def test_error_entry_to_dict_omits_unfetched_components() -> None:
    entry = ErrorEntry.from_element(_entry(7, "RHEL-42"))

    assert "components" not in entry.to_dict()

    entry.components = ["openssl"]
    assert entry.to_dict()["components"] == ["openssl"]


def test_error_entry_signature_extracts_tool_name() -> None:
    assert ErrorEntry(issue="RHEL-1", reason="get_patch_from_url_full: boom", parsed=True).signature == (
        "get_patch_from_url_full"
    )
    assert ErrorEntry(issue="RHEL-1", reason="no prefix here", parsed=True).signature == "no prefix here"[:40]


def test_error_entry_component_str_handles_missing_lookup() -> None:
    plain = ErrorEntry(issue="RHEL-1", reason="r", parsed=True)
    empty = ErrorEntry(issue="RHEL-1", reason="r", parsed=True, components=[])
    kernel = ErrorEntry(issue="RHEL-1", reason="r", parsed=True, components=["kernel"])

    assert plain.component_str == "-"
    assert empty.component_str == "-"
    assert kernel.component_str == "kernel"


def test_jira_enricher_keeps_open_and_unknown_issues() -> None:
    entries = [ErrorEntry(issue=k, reason="r", parsed=True) for k in ["RHEL-1", "RHEL-2", "RHEL-3", "?"]]
    enricher = JiraEnricher()
    flexmock(enricher).should_receive("fetch").and_return(
        {
            "RHEL-1": {"status": "done", "components": ["openssl"]},
            "RHEL-2": {"status": "indeterminate", "components": []},
        }
    )

    result = enricher.enrich(entries)

    assert result is not None
    kept, closed = result
    assert [e.issue for e in kept] == ["RHEL-2", "RHEL-3", "?"]
    assert [e.issue for e in closed] == ["RHEL-1"]
    assert kept[0].components == []
    assert kept[1].components is None  # unknown issue: no Jira info


def test_main_hides_closed_issues_by_default(monkeypatch, capsys) -> None:
    flexmock(error_list.JiraEnricher).should_receive("fetch").with_args(["RHEL-1", "RHEL-2"]).and_return(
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
    flexmock(error_list.JiraEnricher).should_receive("fetch").never()

    out = _run_main(monkeypatch, capsys, _dump(_entry(2, "RHEL-2"), _entry(1, "RHEL-1")), "--include-closed")

    assert [e["issue"] for e in out["entries"]] == ["RHEL-2", "RHEL-1"]
    assert out["hidden_closed"] == 0
    assert all("components" not in e for e in out["entries"])


def test_main_shows_everything_when_lookup_fails(monkeypatch, capsys) -> None:
    flexmock(error_list.JiraEnricher).should_receive("fetch").and_return(None).once()

    out = _run_main(monkeypatch, capsys, _dump(_entry(1, "RHEL-1")))

    assert [e["issue"] for e in out["entries"]] == ["RHEL-1"]
    assert out["hidden_closed"] == 0


def test_jira_enricher_fetch_skips_gateway_without_keys() -> None:
    flexmock(subprocess).should_receive("run").never()
    assert JiraEnricher().fetch([]) == {}


@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("ok", {"RHEL-1": {"status": "done", "components": ["openssl"]}}),
        ("exit", None),
        ("timeout", None),
        ("garbage", None),
    ],
)
def test_jira_enricher_fetch_via_gateway(outcome, expected) -> None:
    call = (
        flexmock(subprocess)
        .should_receive("run")
        .with_args(
            ["oc", "exec", "-i", "deployment/mcp-gateway", "--", "python3", "-", '["RHEL-1"]'],
            input=JiraEnricher._SCRIPT_PATH.read_bytes(),
            capture_output=True,
            timeout=JiraEnricher._OUTER_TIMEOUT_S,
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
        payload = b'{"RHEL-1": {"status": "done", "components": ["openssl"]}}'
        call.and_return(subprocess.CompletedProcess([], 0, payload, b""))

    assert JiraEnricher().fetch(["RHEL-1"]) == expected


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
                "fields": {
                    "status": {"statusCategory": {"key": "new"}},
                    "components": [],
                },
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
    jira_issue_info.main()  # the module JiraEnricher pipes into the gateway

    assert json.loads(capsys.readouterr().out) == {
        "RHEL-0": {"status": "done", "components": ["openssl"]},
        "RHEL-149": {"status": "new", "components": []},
    }


def test_report_table_renders_issue_component_and_counts(capsys) -> None:
    kept = [
        ErrorEntry.from_element(_entry(2, "RHEL-2")),
        ErrorEntry.from_element(_entry(1, "RHEL-1")),
    ]
    kept[0].components = ["kernel"]
    closed = [ErrorEntry.from_element(_entry(3, "RHEL-3"))]
    closed[0].components = ["openssl"]

    ErrorListReport("error_list", kept, closed).render_table()

    out = capsys.readouterr().out
    assert "error_list: 2 entries (2 parsed, 1 hidden for closed issues" in out
    assert "[kernel]" in out
    assert "2/2 entries are requeueable" in out
    assert "[id=2" in out


def test_requeue_error_script_imports_after_refactor() -> None:
    """Regression: requeue_error imports shared decoders from this module.

    requeue_error re-imports error_list as a top-level module via sys.path,
    so the imported function is a different object — assert it behaves.
    """
    from openshift.scripts import requeue_error

    assert requeue_error.try_json('{"error_id": 7}') == {"error_id": 7}
    assert requeue_error.try_json("not json") is None
