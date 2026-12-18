import atexit
import contextlib
import logging
import re
import threading
from typing import Any

import sentry_sdk
from beeai_framework.emitter import Emitter
from openinference.instrumentation.beeai import BeeAIInstrumentor
from opentelemetry import trace as trace_api
from opentelemetry.baggage import get_baggage
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk import trace as trace_sdk
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from ymir.common.constants import is_sustaining_deployment
from ymir.common.logging_setup import current_jira_issue, current_workflow

logger = logging.getLogger(__name__)

# The MrTestingAnalystWorkflow root span copies the whole workflow state onto itself at every step
# (openinference's workflow processor), which overflowed 1024 attributes on a real MR.
SPAN_ATTRIBUTE_LIMIT = 8192

# Span/resource attribute identifying which workstream produced the trace:
# Sustaining Engineering (SE) runs its own deployments (SUSTAINING=true);
# everything else belongs to Product Engineering (PE). Reports use this to
# split runs per workstream.
WORKSTREAM_ATTRIBUTE = "workstream.name"


def _workstream() -> str:
    """Return the workstream recorded on traces: ``SE`` or ``PE``."""
    return "SE" if is_sustaining_deployment() else "PE"


class AgentSpanProcessor(SpanProcessor):
    def __init__(self, workstream: str | None = None, *, include_workstream: bool = True) -> None:
        # Fall back to the deployment's own value so a processor constructed
        # without an explicit workstream can never disagree with the resource
        # attribute set in setup_observability().
        self._workstream = (workstream or _workstream()) if include_workstream else None
        self._agent_by_span: dict[int, str] = {}
        self._lock = threading.Lock()

    def set_jira_issue(self, jira_issue: str | None) -> None:
        current_jira_issue.set(jira_issue)

    @contextlib.contextmanager
    def jira_issue_context(self, jira_issue: str | None):
        """Set the jira issue attribute on all spans created within the context."""
        token = current_jira_issue.set(jira_issue)
        try:
            yield
        finally:
            current_jira_issue.reset(token)

    @contextlib.contextmanager
    def start_transaction(
        self,
        jira_issue: str | None,
        workflow: str | None,
    ):
        name = f"{workflow} for {jira_issue}" if jira_issue else f"{workflow}"
        with sentry_sdk.start_transaction(op=f"agent.{workflow}", name=name) as transaction:
            transaction.set_data("workflow", workflow)
            transaction.set_data("jira_issue", jira_issue)

            issue_token = current_jira_issue.set(jira_issue)
            workflow_token = current_workflow.set(workflow)
            try:
                yield
            finally:
                current_jira_issue.reset(issue_token)
                current_workflow.reset(workflow_token)

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        if span.is_recording():
            if self._workstream and WORKSTREAM_ATTRIBUTE not in (span.attributes or {}):
                span.set_attribute(WORKSTREAM_ATTRIBUTE, self._workstream)
            jira_issue = current_jira_issue.get() or get_baggage("jira.issue", context=parent_context)
            if jira_issue:
                span.set_attribute("jira.issue", jira_issue)
            workflow = current_workflow.get() or get_baggage("workflow.name", context=parent_context)
            if workflow:
                span.set_attribute("workflow.name", workflow)
            agent = (span.attributes or {}).get("gen_ai.agent.name")
            if not agent and span.name.endswith(("Agent", "Analyst")):
                agent = span.name
            if not agent:
                parent_span_id = trace_api.get_current_span(parent_context).get_span_context().span_id
                if parent_span_id:
                    with self._lock:
                        agent = self._agent_by_span.get(parent_span_id)
            if agent:
                span.set_attribute("agent.name", agent)
                with self._lock:
                    self._agent_by_span[span.context.span_id] = agent

    def on_end(self, span: ReadableSpan) -> None:
        with self._lock:
            self._agent_by_span.pop(getattr(span.context, "span_id", None), None)

    def shutdown(self) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def _setup_tool_error_logging() -> None:
    def on_tool_error(data: Any, meta: Any) -> None:
        if (error := getattr(data, "error", None)) is None:
            return
        if not (additional_context := (getattr(error, "context", None) or {}).get("additional_context")):
            return
        logger.error(f"Tool {meta.creator} additional context: {additional_context}")
        span = trace_api.get_current_span()
        if span.is_recording():
            for key, value in additional_context.items():
                span.set_attribute(f"metadata.{key}", str(value))

    Emitter.root().on(re.compile(r"^tool\..+\.error$"), on_tool_error)


def setup_observability(endpoint: str) -> AgentSpanProcessor:
    workstream = _workstream()
    resource = Resource(attributes={WORKSTREAM_ATTRIBUTE: workstream})
    # LLM spans flatten every message and tool schema into attributes, and workflow root spans hold the full
    # state per step; the SDK default of 128 drops the oldest ones (including jira.issue).
    span_limits = trace_sdk.SpanLimits(max_span_attributes=SPAN_ATTRIBUTE_LIMIT)
    tracer_provider = trace_sdk.TracerProvider(resource=resource, span_limits=span_limits)
    processor = AgentSpanProcessor(workstream)
    tracer_provider.add_span_processor(processor)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint)))
    trace_api.set_tracer_provider(tracer_provider)
    atexit.register(tracer_provider.shutdown)
    BeeAIInstrumentor().instrument()
    _setup_tool_error_logging()
    return processor
