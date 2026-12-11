"""Temporal tracing with an unambiguous triage ingress completion marker."""

import asyncio
from dataclasses import replace

from temporalio import workflow
from temporalio.contrib.opentelemetry import TracingInterceptor, TracingWorkflowInboundInterceptor
from temporalio.exceptions import FailureError


class _WorkflowTracingInterceptor(TracingWorkflowInboundInterceptor):
    async def execute_workflow(self, input):
        terminal = False
        try:
            result = await super().execute_workflow(input)
            terminal = True
            return result
        except FailureError:
            terminal = True
            raise
        except asyncio.CancelledError:
            # The SDK also cancels the coroutine when evicting it from cache,
            # but marks that cleanup as replay before delivering cancellation.
            terminal = not workflow.unsafe.is_replaying()
            raise
        finally:
            if terminal and workflow.info().workflow_type == "TriageIngressWorkflow":
                self._completed_span(
                    "Terminal:TriageIngressWorkflow",
                    additional_attributes={"ymir.triage.ingress_terminal": True},
                )


class YmirTracingInterceptor(TracingInterceptor):
    def workflow_interceptor_class(self, input):
        super().workflow_interceptor_class(input)
        return _WorkflowTracingInterceptor

    def _completed_workflow_span(self, params):
        # This marker must also be exported for workflows started without a
        # traced client; preserve the SDK's default for all other spans.
        if params.name == "Terminal:TriageIngressWorkflow":
            params = replace(params, parent_missing=False)
        return super()._completed_workflow_span(params)
