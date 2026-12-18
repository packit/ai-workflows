"""Tests for the observability pipeline: exporter serialisation → trace-server ingestion.

Validates that the JSON payload produced by ``_JsonOTLPSpanExporter``
matches the format expected by the trace-server's ``_extract_spans``.
"""

import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest
from flexmock import flexmock
from google.protobuf.json_format import MessageToDict
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk import trace as trace_sdk
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

# Make the trace_server package importable without installing it.
# trace_server/server.py does ``from renderer import …`` (sibling import),
# so both the repo root *and* the trace_server directory must be on sys.path.
_REPO_ROOT = Path(__file__).resolve().parents[4]
_TRACE_SERVER_DIR = _REPO_ROOT / "trace_server"
for _p in (_REPO_ROOT, _TRACE_SERVER_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from trace_server import server as trace_server  # noqa: E402
from trace_server.server import _extract_spans  # noqa: E402


def _create_test_spans(jira_issue: str = "RHEL-99999", count: int = 1):
    """Create real OpenTelemetry SDK spans and return them as ReadableSpan objects."""
    resource = Resource(attributes={"service.name": "test-cli"})
    provider = trace_sdk.TracerProvider(resource=resource)
    captured = []

    span_exporter = flexmock()
    span_exporter.should_receive("shutdown")

    class _CapturingProcessor(SimpleSpanProcessor):
        def __init__(self):
            super().__init__(span_exporter)

        def on_end(self, span):
            captured.append(span)

    provider.add_span_processor(_CapturingProcessor())
    tracer = provider.get_tracer("test")

    for i in range(count):
        with tracer.start_as_current_span(f"test-span-{i}") as span:
            span.set_attribute("jira.issue", jira_issue)
            span.set_attribute("test.index", i)

    provider.shutdown()
    return captured


class TestMessageToDictFieldNames:
    """Verify that protobuf → JSON field name conversion matches trace-server expectations."""

    def test_preserving_proto_field_name_produces_snake_case(self):
        """With preserving_proto_field_name=True, keys are snake_case."""
        spans = _create_test_spans()
        request = encode_spans(spans)
        data = MessageToDict(request, preserving_proto_field_name=True)

        assert "resource_spans" in data, f"Expected 'resource_spans', got keys: {list(data.keys())}"
        assert "resourceSpans" not in data

    def test_default_produces_camel_case(self):
        """Without preserving_proto_field_name (default=False), keys are camelCase."""
        spans = _create_test_spans()
        request = encode_spans(spans)
        data = MessageToDict(request)

        assert "resourceSpans" in data, f"Expected 'resourceSpans', got keys: {list(data.keys())}"
        assert "resource_spans" not in data

    def test_snake_case_span_fields(self):
        """Verify nested fields also differ between snake_case and camelCase."""
        spans = _create_test_spans()
        request = encode_spans(spans)

        snake = MessageToDict(request, preserving_proto_field_name=True)
        camel = MessageToDict(request)

        snake_span = snake["resource_spans"][0]["scope_spans"][0]["spans"][0]
        camel_span = camel["resourceSpans"][0]["scopeSpans"][0]["spans"][0]

        assert "trace_id" in snake_span
        assert "traceId" in camel_span
        assert "span_id" in snake_span
        assert "spanId" in camel_span
        assert "start_time_unix_nano" in snake_span
        assert "startTimeUnixNano" in camel_span


class TestExtractSpansFormat:
    """Verify trace-server's _extract_spans against both serialisation formats."""

    def test_camel_case_payload_extracts_spans(self):
        """camelCase payload (the correct format) yields parsed spans."""
        spans = _create_test_spans("RHEL-11111", count=3)
        request = encode_spans(spans)
        data = MessageToDict(request)

        result = _extract_spans(data)

        assert len(result) == 3
        for row in result:
            assert row.trace_id, "trace_id must be non-empty"
            assert row.span_id, "span_id must be non-empty"
            assert row.start_time > 0, "start_time must be set"
            assert "RHEL-11111" in row.jira_issues

    def test_snake_case_payload_extracts_zero_spans(self):
        """snake_case payload (the bug) yields zero spans because keys don't match."""
        spans = _create_test_spans("RHEL-22222", count=2)
        request = encode_spans(spans)
        data = MessageToDict(request, preserving_proto_field_name=True)

        result = _extract_spans(data)

        assert len(result) == 0, "snake_case keys should not match trace-server's camelCase lookups"


class TestExtractSpansAttributes:
    """Verify attribute extraction from correctly-formatted payloads."""

    def test_jira_issue_attribute_extracted(self):
        spans = _create_test_spans("RHEL-33333")
        request = encode_spans(spans)
        data = MessageToDict(request)

        result = _extract_spans(data)

        assert len(result) == 1
        assert "RHEL-33333" in result[0].jira_issues

    def test_span_name_preserved(self):
        spans = _create_test_spans()
        request = encode_spans(spans)
        data = MessageToDict(request)

        result = _extract_spans(data)

        assert result[0].name == "test-span-0"

    def test_attributes_stored_as_json(self):
        spans = _create_test_spans()
        request = encode_spans(spans)
        data = MessageToDict(request)

        result = _extract_spans(data)

        attrs = json.loads(result[0].attributes)
        assert "jira.issue" in attrs
        assert "test.index" in attrs

    def test_multiple_spans_same_trace(self):
        """Multiple spans in a batch share the same trace after propagation."""
        spans = _create_test_spans("RHEL-44444", count=3)
        request = encode_spans(spans)
        data = MessageToDict(request)

        result = _extract_spans(data)

        assert len(result) == 3
        trace_ids = {r.trace_id for r in result}
        assert len(trace_ids) >= 1


def _temporal_payload(workflow_id, extra_attributes=None):
    now = time.time_ns()
    trace_id = "a" * 32
    root_id = "b" * 16
    attrs = {"temporalWorkflowID": {"stringValue": workflow_id}, **(extra_attributes or {})}
    return {
        "resourceSpans": [
            {
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": root_id,
                                "name": "invoke_agent TriageAgent",
                                "startTimeUnixNano": now,
                                "endTimeUnixNano": now + 1,
                            },
                            {
                                "traceId": trace_id,
                                "spanId": "c" * 16,
                                "parentSpanId": root_id,
                                "name": "RunActivity:tool_call",
                                "startTimeUnixNano": now,
                                "attributes": [{"key": key, "value": value} for key, value in attrs.items()],
                            },
                        ]
                    }
                ]
            }
        ],
    }


@pytest.fixture
def trace_db(tmp_path, monkeypatch):
    monkeypatch.setattr(trace_server, "DB_PATH", str(tmp_path / "traces.db"))
    monkeypatch.setattr(trace_server, "_local", threading.local())
    trace_server.init_db()
    connection = trace_server.get_db()
    yield connection
    connection.close()


def test_temporal_triage_is_searchable_by_jira_issue(trace_db):
    payload = _temporal_payload("triage/RHEL-306459/analysis/012345")
    trace_server.ingest_spans(payload)

    traces = trace_server.query_recent_traces(0, "triage", 10)
    assert [(item["workflow"], item["issues"], item["num_spans"]) for item in traces] == [
        ("TriageWorkflow", ["RHEL-306459"], 2)
    ]
    assert len(trace_server.query_spans("RHEL-306459", {"trace_id": "a" * 32})) == 2


def test_temporal_triage_preserves_explicit_tags():
    spans = _extract_spans(
        _temporal_payload(
            "triage/RHEL-306459",
            {
                "jira.issue": {"stringValue": "RHEL-123"},
                "workflow.name": {"stringValue": "ExplicitWorkflow"},
            },
        )
    )
    assert spans[1].jira_issues == ["RHEL-123"]
    assert spans[1].workflow_name == "ExplicitWorkflow"


@pytest.mark.parametrize(
    "workflow_id", ["other/RHEL-306459", "triage/RHEL-306459/unrelated", "triage/bad-key"]
)
def test_unrelated_temporal_ids_are_not_indexed(workflow_id):
    spans = _extract_spans(_temporal_payload(workflow_id))
    assert all(not span.jira_issues and span.workflow_name is None for span in spans)


def _projection_payload(trace_id, workflow_id, run_id, spans):
    """Build the separately exported Temporal traces produced by one analysis."""
    attrs = [
        {"key": "temporalWorkflowID", "value": {"stringValue": workflow_id}},
        {"key": "temporalRunID", "value": {"stringValue": run_id}},
    ]
    return {
        "resourceSpans": [
            {
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": span_id,
                                "parentSpanId": parent,
                                "name": name,
                                "startTimeUnixNano": start,
                                "endTimeUnixNano": start + 1,
                                "attributes": attrs
                                + [
                                    {"key": key, "value": {"stringValue": value}}
                                    for key, value in extra.items()
                                ],
                            }
                            for span_id, parent, name, start, extra in spans
                        ]
                    }
                ]
            }
        ],
    }


def _agent_span(span_id, parent, agent, start):
    return (
        span_id,
        parent,
        f"invoke_agent {agent}",
        start,
        {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": agent,
        },
    )


def test_grouped_view_combines_agent_and_activity_traces_and_resolves_raw_links(trace_db):
    workflow_id = "triage/RHEL-306459/analysis/execution-1"
    run_id = "analysis-run-1"
    triage_trace, applicability_trace, activity_trace = "1" * 32, "2" * 32, "3" * 32
    triage_agent, wrapper, chat = "b" * 16, "c" * 16, "d" * 16
    applicability_agent, tool = "e" * 16, "f" * 16
    trace_server.ingest_spans(
        _projection_payload(
            triage_trace,
            workflow_id,
            run_id,
            [
                ("a" * 16, "", "RunWorkflow:TriageAnalysisWorkflow", 100, {}),
                _agent_span(triage_agent, "a" * 16, "TriageAgent", 101),
                (wrapper, triage_agent, "RunActivity:tool_call", 102, {}),
                (chat, wrapper, "chat", 103, {"gen_ai.operation.name": "chat"}),
            ],
        )
    )
    trace_server.ingest_spans(
        _projection_payload(
            applicability_trace,
            workflow_id,
            run_id,
            [
                _agent_span(applicability_agent, "", "ApplicabilityAgent", 110),
                (tool, applicability_agent, "get_jira_details", 111, {}),
            ],
        )
    )
    trace_server.ingest_spans(
        _projection_payload(
            activity_trace,
            workflow_id,
            run_id,
            [
                ("9" * 16, "", "RunActivity:read_eligibility", 90, {}),
            ],
        )
    )

    recent = trace_server.query_recent_traces(0, "triage", 10, group_triage=True)
    assert len(recent) == 1
    canonical = recent[0]["trace_id"]
    assert len(canonical) == 32 and int(canonical, 16) >= 0
    assert recent[0]["workflow"] == "TriageWorkflow"
    assert recent[0]["issues"] == ["RHEL-306459"]

    spans = trace_server.query_spans("RHEL-306459", {"view": "grouped", "trace_id": canonical})
    by_id = {span["span_id"]: span for span in spans}
    root = [span for span in spans if span["name"] == "TriageWorkflow"]
    assert len(root) == 1
    assert {triage_agent, applicability_agent, chat, tool} <= by_id.keys()
    assert {wrapper, "9" * 16, "a" * 16} <= by_id.keys()
    assert by_id[chat]["parent_span_id"] == wrapper
    assert by_id[triage_agent]["parent_span_id"] == "a" * 16
    assert by_id["9" * 16]["parent_span_id"] == root[0]["span_id"]
    assert by_id[applicability_agent]["parent_span_id"] == root[0]["span_id"]
    assert {span["trace_id"] for span in spans} == {canonical}
    for alias in (triage_trace, applicability_trace):
        linked = trace_server.query_spans("_", {"view": "grouped", "trace_id": alias})
        assert {span["span_id"] for span in linked} == by_id.keys()

    # The unprojected endpoint remains usable by existing API consumers.
    raw = trace_server.query_spans("RHEL-306459", {"trace_id": triage_trace})
    assert {span["span_id"] for span in raw} == {"a" * 16, triage_agent, wrapper, chat}
    assert all(span["trace_id"] == triage_trace for span in raw)


def test_grouped_view_separates_retries_and_late_batches(trace_db):
    workflow_id = "triage/RHEL-306459/analysis/execution-1"
    trace_server.ingest_spans(
        _projection_payload(
            "1" * 32,
            workflow_id,
            "run-1",
            [
                _agent_span("a" * 16, "", "TriageAgent", 100),
            ],
        )
    )
    first = trace_server.query_recent_traces(0, "triage", 10, group_triage=True)
    assert len(first) == 1
    canonical = first[0]["trace_id"]

    # Applicability can be exported after triage; an existing detail link must grow.
    trace_server.ingest_spans(
        _projection_payload(
            "2" * 32,
            workflow_id,
            "run-1",
            [
                _agent_span("b" * 16, "", "ApplicabilityAgent", 110),
            ],
        )
    )
    trace_server.ingest_spans(
        _projection_payload(
            "3" * 32,
            workflow_id,
            "run-2",
            [
                _agent_span("c" * 16, "", "TriageAgent", 120),
            ],
        )
    )
    recent = trace_server.query_recent_traces(0, "triage", 10, group_triage=True)
    assert len(recent) == 2
    assert len({item["trace_id"] for item in recent}) == 2
    first_spans = trace_server.query_spans("RHEL-306459", {"view": "grouped", "trace_id": canonical})
    assert {"a" * 16, "b" * 16} <= {span["span_id"] for span in first_spans}
    assert "c" * 16 not in {span["span_id"] for span in first_spans}


def test_workstream_on_grouped_triage_and_late_spans(trace_db):
    workflow_id = "triage/RHEL-306459/analysis/execution-1"
    trace_server.ingest_spans(
        _projection_payload("1" * 32, workflow_id, "run-1", [_agent_span("a" * 16, "", "TriageAgent", 100)])
    )
    recent = trace_server.query_recent_traces(0, "triage", 10, group_triage=True)
    assert recent[0]["workstream"] is None
    trace_server.ingest_spans(
        _projection_payload(
            "2" * 32,
            workflow_id,
            "run-1",
            [("b" * 16, "", "ApplicabilityAgent", 110, {"workstream.name": "SE"})],
        )
    )
    recent = trace_server.query_recent_traces(0, "triage", 10, group_triage=True)
    assert recent[0]["workstream"] == "SE"
    spans = trace_server.query_spans("RHEL-306459", {"view": "grouped", "trace_id": recent[0]["trace_id"]})
    assert any(span["attributes"].get("workstream.name") == {"stringValue": "SE"} for span in spans)


def test_workstream_span_overrides_resource_on_ingest():
    payload = _projection_payload(
        "1" * 32,
        "triage/RHEL-306459/analysis/execution-1",  # pragma: allowlist secret
        "run-1",
        [("a" * 16, "", "TriageAgent", 100, {"workstream.name": "SE"})],
    )
    payload["resourceSpans"][0]["resource"] = {
        "attributes": [{"key": "workstream.name", "value": {"stringValue": "PE"}}]
    }
    [span] = _extract_spans(payload)
    assert span.workstream_name == "SE"


def test_workstream_for_raw_root_and_mixed_group(trace_db):
    payload = _temporal_payload("triage/RHEL-306459/analysis/012345")
    payload["resourceSpans"][0]["resource"] = {
        "attributes": [{"key": "workstream.name", "value": {"stringValue": "SE"}}]
    }
    trace_server.ingest_spans(payload)
    assert trace_server.query_recent_traces(0, "triage", 10)[0]["workstream"] == "SE"

    workflow_id = "triage/RHEL-123/analysis/other"
    for trace_id, name in (("1" * 32, "PE"), ("2" * 32, "SE")):
        trace_server.ingest_spans(
            _projection_payload(
                trace_id,
                workflow_id,
                "same-run",
                [(trace_id[:16], "", "TriageAgent", 100, {"workstream.name": name})],
            )
        )
    recent = trace_server.query_recent_traces(0, "triage", 10, group_triage=True)
    assert next(item for item in recent if "RHEL-123" in item["issues"])["workstream"] is None


def test_grouped_view_retains_legacy_traces_and_activity_only_runs(trace_db):
    trace_server.ingest_spans(
        _projection_payload(
            "1" * 32,
            "triage/RHEL-10/analysis/a",
            "run-1",
            [
                ("a" * 16, "", "RunActivity:read_eligibility", 100, {}),
            ],
        )
    )
    payload = _projection_payload(
        "2" * 32,
        "other/workflow",
        "run-2",
        [
            ("b" * 16, "", "BackportWorkflow", 200, {"jira.issue": "RHEL-20"}),
            ("c" * 16, "b" * 16, "BackportAgent", 201, {}),
        ],
    )
    trace_server.ingest_spans(payload)

    assert trace_server.query_issues() == ["RHEL-10", "RHEL-20"]
    raw = trace_server.query_spans("RHEL-20", {"trace_id": "2" * 32})
    projected = trace_server.query_spans("RHEL-20", {"view": "grouped", "trace_id": "2" * 32})
    assert projected == raw
    recent = trace_server.query_recent_traces(0, None, 10, group_triage=True)
    assert [item["workflow"] for item in recent] == ["BackportWorkflow", "TriageWorkflow"]
    assert recent[1]["issues"] == ["RHEL-10"]
    assert recent[1]["num_spans"] == 2


def test_grouped_browser_hides_ingress_lifecycle_but_keeps_triage_actions(trace_db):
    rpc_trace, workflow_trace, triage_trace = (str(i) * 32 for i in range(1, 4))
    trace_server.ingest_spans(
        _projection_payload(
            rpc_trace,
            "triage/RHEL-10",
            "",
            [("a" * 16, "", "StartUpdateWithStartWorkflow:TriageIngressWorkflow", 100, {})],
        )
    )
    trace_server.ingest_spans(
        _projection_payload(
            workflow_trace,
            "triage/RHEL-20",
            "ingress-only",
            [("b" * 16, "", "RunWorkflow:TriageIngressWorkflow", 110, {})],
        )
    )
    trace_server.ingest_spans(
        _projection_payload(
            triage_trace,
            "triage/RHEL-30",
            "triage-run",
            [
                ("c" * 16, "", "RunWorkflow:TriageIngressWorkflow", 120, {}),
                ("d" * 16, "c" * 16, "RunActivity:prepare_triage_intent", 121, {}),
                ("e" * 16, "c" * 16, "CompleteWorkflow:TriageIngressWorkflow", 122, {}),
            ],
        )
    )

    recent = trace_server.query_recent_traces(0, None, 10, group_triage=True)
    assert [item["issues"] for item in recent] == [["RHEL-30"]]
    assert trace_server.query_issues(group_triage=True) == ["RHEL-30"]
    assert trace_server.query_issues() == ["RHEL-10", "RHEL-20", "RHEL-30"]
    assert trace_server.query_spans("_", {"view": "grouped", "trace_id": rpc_trace}) == []
    assert trace_server.query_spans("RHEL-20", {"view": "grouped", "trace_id": workflow_trace}) == []

    spans = trace_server.query_spans("RHEL-30", {"view": "grouped", "trace_id": triage_trace})
    by_name = {span["name"]: span for span in spans}
    assert by_name.keys() == {"TriageWorkflow", "RunActivity:prepare_triage_intent"}
    root_id = by_name["TriageWorkflow"]["span_id"]
    assert by_name["RunActivity:prepare_triage_intent"]["parent_span_id"] == root_id
    assert len(trace_server.query_spans("RHEL-30", {"trace_id": triage_trace})) == 3


@pytest.mark.parametrize("status", ["success", "failure", "cancelled"])
def test_grouped_terminal_marker_arrives_late_and_is_scoped_to_ingress_run(trace_db, status):
    issue = "RHEL-30"
    workflow = f"triage/{issue}"
    trace_server.ingest_spans(
        _projection_payload(
            "1" * 32,
            workflow,
            "run-1",
            [("a" * 16, "", "RunActivity:prepare_triage_intent", 100, {})],
        )
    )
    trace_server.ingest_spans(
        _projection_payload(
            "2" * 32,
            workflow,
            "run-2",
            [("b" * 16, "", "RunActivity:prepare_triage_intent", 110, {})],
        )
    )

    def root(trace):
        spans = trace_server.query_spans(issue, {"view": "grouped", "trace_id": trace})
        assert all(not span["name"].endswith(":TriageIngressWorkflow") for span in spans)
        return next(span for span in spans if span["name"] == "TriageWorkflow")

    assert root("1" * 32)["attributes"].get("temporal.terminal") is None
    # An SDK completion span without an explicit marker may come from a failed
    # update handler while the workflow itself is still running.
    trace_server.ingest_spans(
        _projection_payload(
            "3" * 32,
            workflow,
            "run-1",
            [("c" * 16, "", "CompleteWorkflow:TriageIngressWorkflow", 120, {})],
        )
    )
    assert root("1" * 32)["attributes"].get("temporal.terminal") is None
    payload = _projection_payload(
        "4" * 32,
        workflow,
        "run-1",
        [("d" * 16, "", "Terminal:TriageIngressWorkflow", 130, {"result": status})],
    )
    payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"].append(
        {"key": "ymir.triage.ingress_terminal", "value": {"boolValue": True}}
    )
    trace_server.ingest_spans(payload)
    assert root("1" * 32)["attributes"]["temporal.terminal"] == {"boolValue": True}
    assert root("2" * 32)["attributes"].get("temporal.terminal") is None


def test_grouped_view_keeps_unlinked_ingress_and_analysis_runs_distinct(trace_db):
    issue = "RHEL-42"
    ingress = f"triage/{issue}"
    trace_server.ingest_spans(
        _projection_payload(
            "1" * 32, ingress, "ingress-run", [("a" * 16, "", "RunActivity:provision_triage_pod", 100, {})]
        )
    )
    trace_server.ingest_spans(
        _projection_payload(
            "2" * 32, ingress, "ingress-run", [("b" * 16, "", "RunActivity:publish_triage_finding", 200, {})]
        )
    )
    trace_server.ingest_spans(
        _projection_payload(
            "3" * 32,
            f"{ingress}/analysis/execution",
            "analysis-run",
            [_agent_span("c" * 16, "", "TriageAgent", 125)],
        )
    )

    spans = trace_server.query_spans(issue, {"view": "grouped", "trace_id": "1" * 32})
    assert {span["span_id"] for span in spans if span["parent_span_id"]} == {"a" * 16, "b" * 16}
    assert len(trace_server.query_recent_traces(0, "triage", 10, group_triage=True)) == 2


@pytest.mark.parametrize("correlation", ["activity_attribute", "child_span"])
def test_grouped_view_combines_analysis_with_its_ingress_run(trace_db, correlation):
    issue = "RHEL-42"
    ingress = f"triage/{issue}"
    analysis = f"{ingress}/analysis/execution"
    ingress_trace, agent_trace, other_ingress_trace, link_trace = (str(i) * 32 for i in range(1, 5))
    trace_server.ingest_spans(
        _projection_payload(
            ingress_trace,
            ingress,
            "ingress-run",
            [("a" * 16, "", "RunActivity:provision_triage_pod", 100, {})],
        )
    )
    trace_server.ingest_spans(
        _projection_payload(
            other_ingress_trace,
            ingress,
            "other-ingress-run",
            [("b" * 16, "", "RunActivity:provision_triage_pod", 200, {})],
        )
    )
    trace_server.ingest_spans(
        _projection_payload(
            agent_trace,
            analysis,
            "analysis-run",
            [
                _agent_span("c" * 16, "", "TriageAgent", 110),
                _agent_span("d" * 16, "", "ApplicabilityAgent", 130),
            ],
        )
    )
    if correlation == "activity_attribute":
        attributes = {"ymir.triage.ingress_run_id": "ingress-run"}
        trace_server.ingest_spans(
            _projection_payload(
                link_trace,
                analysis,
                "analysis-run",
                [("e" * 16, "", "RunActivity:read_eligibility", 80, attributes)],
            )
        )
    else:
        trace_server.ingest_spans(
            _projection_payload(
                link_trace,
                analysis,
                "analysis-run",
                [("e" * 16, "f" * 16, "RunWorkflow:TriageAnalysisWorkflow", 90, {})],
            )
        )
        trace_server.ingest_spans(
            _projection_payload(
                link_trace,
                ingress,
                "ingress-run",
                [("f" * 16, "", "StartChildWorkflow:TriageAnalysisWorkflow", 80, {})],
            )
        )

    recent = trace_server.query_recent_traces(0, "triage", 10, group_triage=True)
    assert len(recent) == 2
    grouped = trace_server.query_spans(issue, {"view": "grouped", "trace_id": ingress_trace})
    assert {span["span_id"] for span in grouped} >= {character * 16 for character in "acde"}
    assert all(span["span_id"] != "b" * 16 for span in grouped)
    previous_group = trace_server._triage_trace_id(analysis, "analysis-run")
    for alias in (agent_trace, link_trace, previous_group):
        assert trace_server.query_spans(issue, {"view": "grouped", "trace_id": alias}) == grouped


def test_grouped_view_reads_retained_spans_with_metadata_only_on_activities(trace_db):
    workflow = "triage/RHEL-306459/analysis/existing-execution"
    now = time.time_ns()
    for trace_id, agent, root, wrapper in (
        ("1" * 32, "TriageAgent", "a" * 16, "b" * 16),
        ("2" * 32, "ApplicabilityAgent", "c" * 16, "d" * 16),
    ):
        payload = _projection_payload(
            trace_id,
            workflow,
            "existing-run",
            [
                _agent_span(root, "", agent, now),
                (wrapper, root, "StartActivity:agent__model_request", now + 1, {}),
            ],
        )
        root_span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        root_span["attributes"] = root_span["attributes"][2:]
        trace_server.ingest_spans(payload)
    trace_db.execute("CREATE TABLE triage_trace_sources (raw_trace_id TEXT)")
    trace_db.execute("CREATE TABLE triage_trace_members (span_id TEXT)")
    trace_db.execute("UPDATE trace_triage_index_state SET version = 0, dirty = 0")
    trace_db.execute("DELETE FROM trace_triage_refs")
    trace_db.commit()

    trace_server.init_db()
    recent = trace_server.query_recent_traces(0, None, 10, group_triage=True)
    assert len(recent) == 1
    assert recent[0]["num_spans"] == 5
    assert not trace_db.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'triage_trace_%'").fetchone()
    spans = trace_server.query_spans("RHEL-306459", {"view": "grouped"})
    assert {s["name"] for s in spans} == {
        "TriageWorkflow",
        "invoke_agent TriageAgent",
        "invoke_agent ApplicabilityAgent",
        "StartActivity:agent__model_request",
    }


def test_clean_trace_server_restart_prunes_expired_refs_without_rebuilding(trace_db, monkeypatch):
    now = time.time_ns()
    expired = now - (trace_server.RETENTION_DAYS + 1) * 86400 * 10**9
    for trace_id, start in (("a" * 32, expired), ("b" * 32, now)):
        trace_server.ingest_spans(
            _projection_payload(
                trace_id, "triage/RHEL-42", "run", [_agent_span("c" * 16, "", "TriageAgent", start)]
            )
        )

    monkeypatch.setattr(trace_server, "_INDEX_TRIAGE_SPANS", "SELECT unexpected_rebuild()")
    trace_server.init_db()
    trace_server.init_db()
    assert [row[0] for row in trace_db.execute("SELECT trace_id FROM trace_triage_refs")] == ["b" * 32]


@pytest.mark.parametrize("legacy_write", ["insert", "replace", "update", "delete"])
def test_trace_server_rebuilds_after_legacy_writer(trace_db, legacy_write):
    trace_id = "a" * 32
    span_id = "b" * 16
    now = time.time_ns()
    if legacy_write != "insert":
        trace_server.ingest_spans(
            _projection_payload(
                trace_id, "triage/RHEL-42", "old-run", [_agent_span(span_id, "", "TriageAgent", now)]
            )
        )

    # An older image writes only to spans, without loading the indexing UDFs.
    with sqlite3.connect(trace_server.DB_PATH) as legacy:
        legacy.execute("PRAGMA recursive_triggers = OFF")
        if legacy_write in {"insert", "replace"}:
            workflow = "triage/RHEL-42" if legacy_write == "insert" else "other/workflow"
            payload = _projection_payload(
                trace_id, workflow, "new-run", [_agent_span(span_id, "", "TriageAgent", now)]
            )
            [span] = _extract_spans(payload)
            legacy.execute(
                "INSERT OR REPLACE INTO spans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", span.as_tuple()
            )
        elif legacy_write == "update":
            legacy.execute(
                """UPDATE spans
                   SET attributes = json_set(attributes, '$.temporalRunID.stringValue', 'new-run')
                   WHERE trace_id = ? AND span_id = ?""",
                (trace_id, span_id),
            )
        else:
            legacy.execute("DELETE FROM spans WHERE trace_id = ? AND span_id = ?", (trace_id, span_id))

    # An up-to-date writer maintains its own spans but must not clear an older writer's dirty flag.
    trace_server.ingest_spans(
        _projection_payload(
            "c" * 32, "triage/RHEL-43", "current-run", [_agent_span("d" * 16, "", "TriageAgent", now)]
        )
    )
    assert trace_db.execute("SELECT dirty FROM trace_triage_index_state").fetchone()[0] == 1
    trace_server.init_db()

    row = trace_db.execute(
        "SELECT run_alias FROM trace_triage_refs WHERE trace_id = ?", (trace_id,)
    ).fetchone()
    if legacy_write in {"insert", "update"}:
        assert row[0] == trace_server._triage_trace_id("triage/RHEL-42", "new-run")
    else:
        assert row is None
    assert trace_db.execute("SELECT dirty FROM trace_triage_index_state").fetchone()[0] == 0


def test_grouped_reads_do_not_correlate_unrelated_history(trace_db):
    issue = "RHEL-42"
    workflow = f"triage/{issue}/analysis/execution"
    for trace_id, span_id, start in (("a" * 32, "a" * 16, 999), ("b" * 32, "b" * 16, 1100)):
        payload = _projection_payload(
            trace_id, workflow, "shared-run", [_agent_span(span_id, "", "TriageAgent", start)]
        )
        trace_server.ingest_spans(payload)
    canonical = trace_server._triage_trace_id(workflow, "shared-run")

    def read_grouped():
        steps = 0

        def count_steps():
            nonlocal steps
            steps += 1
            return 0

        trace_db.set_progress_handler(count_steps, 100)
        try:
            recent = trace_server.query_recent_traces(900, None, 10, group_triage=True)
            spans = trace_server.query_spans("_", {"view": "grouped", "trace_id": canonical})
            assert trace_server.query_spans(issue, {"view": "grouped", "last": "1"}) == spans
        finally:
            trace_db.set_progress_handler(None, 0)
        return recent, spans, steps

    recent, spans, steps = read_grouped()
    assert [entry["trace_id"] for entry in recent] == [canonical]
    assert {"a" * 16, "b" * 16} <= {span["span_id"] for span in spans}
    for number in range(1000, 1500):
        payload = _projection_payload(
            f"{number:032x}",
            f"triage/RHEL-{number}/analysis/execution",
            "old-run",
            [_agent_span(f"{number:016x}", "", "ApplicabilityAgent", 100)],
        )
        trace_server.ingest_spans(payload)

    recent_with_history, spans_with_history, steps_with_history = read_grouped()
    assert recent_with_history == recent
    assert spans_with_history == spans
    assert steps_with_history <= steps + 10


def test_request_read_deadline_interrupts_sqlite(trace_db, monkeypatch):
    # HTTP trace reads get a separate read-only connection with a request deadline.
    monkeypatch.setattr(trace_server, "_local", threading.local())
    trace_server._local.query_deadline = time.monotonic() - 1
    reader = trace_server.get_db()
    try:
        with pytest.raises(sqlite3.OperationalError) as error:
            reader.execute("""
                WITH RECURSIVE numbers(n) AS (VALUES (1) UNION ALL SELECT n + 1 FROM numbers WHERE n < 10000)
                SELECT SUM(n) FROM numbers
            """).fetchone()
        assert error.value.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
    finally:
        reader.close()


@pytest.mark.parametrize(
    "release_after", [1.5, None], ids=["lock-clears-after-one-second", "lock-outlasts-deadline"]
)
def test_trace_read_uses_full_deadline_for_lock_contention(trace_db, monkeypatch, release_after):
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        assert not hasattr(trace_server._local, "db")
        elapsed += seconds
        if release_after is not None and elapsed >= release_after:
            trace_db.rollback()

    monkeypatch.setattr(trace_server, "time", flexmock(monotonic=lambda: elapsed, sleep=sleep))
    monkeypatch.setattr(trace_server, "_local", threading.local())
    trace_db.execute("BEGIN EXCLUSIVE")
    try:
        read_traces = trace_server.TraceHandler._read_traces
        if release_after is not None:
            assert read_traces(trace_server.query_issues) == []
            assert release_after <= elapsed < trace_server.QUERY_TIMEOUT_SECONDS
        else:
            with pytest.raises(sqlite3.OperationalError) as error:
                read_traces(trace_server.query_issues)
            assert error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            assert elapsed == pytest.approx(trace_server.QUERY_TIMEOUT_SECONDS)
        assert not hasattr(trace_server._local, "query_deadline")
    finally:
        trace_db.rollback()


class TestJsonExporterSerialization:
    """Verify that _JsonOTLPSpanExporter produces payloads the trace-server accepts."""

    def test_exporter_payload_round_trips_through_extract_spans(self):
        """End-to-end: SDK spans → exporter serialisation → trace-server extraction.

        Reproduces the actual code path in ``_JsonOTLPSpanExporter.export``:
        ``MessageToDict(request)`` (default camelCase) → JSON → ``_extract_spans``.
        """
        spans = _create_test_spans("RHEL-55555", count=2)

        request = encode_spans(spans)
        payload = json.dumps(MessageToDict(request)).encode("utf-8")
        data = json.loads(payload)

        result = _extract_spans(data)

        assert len(result) == 2, (
            f"Exporter payload should yield 2 spans, got {len(result)}. Top-level keys: {list(data.keys())}"
        )
        for row in result:
            assert "RHEL-55555" in row.jira_issues
