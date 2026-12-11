"""Terminal markers distinguish a completed ingress from failed update handlers."""

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from flexmock import flexmock
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from temporalio.client import Client, WorkflowFailureError
from temporalio.contrib.opentelemetry import TracingWorkflowInboundInterceptor
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from ymir.agents.temporal_tracing import YmirTracingInterceptor, _WorkflowTracingInterceptor, workflow

ADDRESS = os.getenv("TEMPORAL_TEST_ADDRESS")


@workflow.defn(name="TriageIngressWorkflow")
class DetachedTriageWorkflow:
    @workflow.run
    async def run(self, wait: bool) -> None:
        if wait:
            await workflow.wait_condition(lambda: False)

    @workflow.query
    def ready(self) -> bool:
        return True


@pytest.mark.parametrize("outcome", ["success", "failure", "task_failure", "cancelled", "evicted"])
def test_ingress_terminal_marker_only_for_run_completion(outcome):
    async def run(_input):
        if outcome == "failure":
            raise ApplicationError("terminal failure")
        if outcome == "task_failure":
            raise ValueError("retry workflow task")
        if outcome in {"cancelled", "evicted"}:
            raise asyncio.CancelledError()
        return "done"

    flexmock(TracingWorkflowInboundInterceptor).should_receive("execute_workflow").replace_with(run)
    flexmock(workflow).should_receive("info").and_return(
        SimpleNamespace(workflow_type="TriageIngressWorkflow")
    )
    flexmock(workflow.unsafe).should_receive("is_replaying").and_return(outcome == "evicted")
    interceptor = object.__new__(_WorkflowTracingInterceptor)
    markers = []
    flexmock(interceptor).should_receive("_completed_span").replace_with(
        lambda name, **kwargs: markers.append((name, kwargs))
    )
    if outcome == "success":
        assert asyncio.run(interceptor.execute_workflow(None)) == "done"
    else:
        error = {
            "failure": ApplicationError,
            "task_failure": ValueError,
            "cancelled": asyncio.CancelledError,
            "evicted": asyncio.CancelledError,
        }[outcome]
        with pytest.raises(error):
            asyncio.run(interceptor.execute_workflow(None))
    if outcome in {"success", "failure", "cancelled"}:
        assert markers == [
            (
                "Terminal:TriageIngressWorkflow",
                {"additional_attributes": {"ymir.triage.ingress_terminal": True}},
            )
        ]
    else:
        assert markers == []


@pytest.mark.asyncio
@pytest.mark.skipif(not ADDRESS, reason="Set TEMPORAL_TEST_ADDRESS to a local Temporal server")
@pytest.mark.parametrize("cancelled", [False, True])
async def test_detached_ingress_exports_its_terminal_run_marker(cancelled):
    provider = TracerProvider()
    try:
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        worker_client = await Client.connect(
            ADDRESS, interceptors=[YmirTracingInterceptor(tracer=provider.get_tracer(__name__))]
        )
        publisher = await Client.connect(ADDRESS)
        token = uuid4().hex
        queue = f"triage-tracing-test-{token}"
        async with Worker(
            worker_client,
            task_queue=queue,
            workflows=[DetachedTriageWorkflow],
            workflow_runner=SandboxedWorkflowRunner(
                restrictions=SandboxRestrictions.default.with_passthrough_modules(
                    DetachedTriageWorkflow.__module__
                )
            ),
        ):
            handle = await publisher.start_workflow(
                DetachedTriageWorkflow.run, cancelled, id=f"triage/RHEL-{int(token, 16)}", task_queue=queue
            )
            if cancelled:
                assert await asyncio.wait_for(handle.query(DetachedTriageWorkflow.ready), 10)
                await handle.cancel()
                with pytest.raises(WorkflowFailureError):
                    await asyncio.wait_for(handle.result(), 10)
            else:
                await asyncio.wait_for(handle.result(), 10)

        [terminal] = [
            span for span in exporter.get_finished_spans() if span.name == "Terminal:TriageIngressWorkflow"
        ]
        assert terminal.attributes["temporalWorkflowID"] == handle.id
        assert terminal.attributes["temporalRunID"] == handle.first_execution_run_id
        assert terminal.attributes["ymir.triage.ingress_terminal"] is True
    finally:
        provider.shutdown()
