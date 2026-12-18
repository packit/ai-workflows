"""Submission contract shared by triage producers and the Temporal worker."""

import asyncio
import os
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from typing import Any

from temporalio import client as temporal_client
from temporalio import common as temporal_common
from temporalio.service import RPCError, RPCStatusCode

from ymir.common.temporal_tls import temporal_tls_config

CONTROL_QUEUE = "ymir-triage-control"
INGRESS_WORKFLOW = "TriageIngressWorkflow"


class TriageBucket(StrEnum):
    STANDARD = "standard"
    SUSTAINING = "sustaining"


def triage_issue_workflow_id(issue: str) -> str:
    return f"triage/{issue.strip().upper()}"


@dataclass
class TriageIntent:
    """Request triage of one Jira issue through Temporal ingress.

    - `issue` is the Jira key used to select the issue's ingress workflow.
    - `request_id` identifies one submission for this issue and mode. Reuse it
      when resending the same request and choose a new one for a deliberate
      rerun. The fetcher uses the Jira `updated` timestamp for discovery and
      the label event ID for maintainer requests.
    - `triggered_by` selects the admission path. Use `discovery` for automatic
      pickup, `user` for a maintainer request, or `retry` for reprocessing.
    - `dry_run` previews triage without writing to Jira or enqueuing downstream
      tasks.
    - `triage_only` publishes the triage finding without chaining downstream
      fix work.
    - `force_cve_triage` proceeds when a valid CVE eligibility decision would
      otherwise defer or skip triage.
    - `triggers` maps Jira trigger labels to their authorized changelog event
      IDs. Ingress consumes a label only if it still matches that event. A
      `ymir_todo` trigger also gives pod provisioning priority.
    - `retry_label` requires the specified Jira label to still be present
      before admitting a retry. Ingress clears it when the retry starts.
    - `retry_comment` optionally explains the retry in Jira when ingress
      consumes `retry_label`.
    - `config_override` supplies per-request RHEL configuration for dry runs
      on workers that explicitly allow test overrides.
    - `bucket` selects standard or Sustaining Engineering processing and
      must match the issue's Jira sustaining label.
    - `coordination_workflow_id` identifies the package-stream coordinator
      that requested a sibling triage.
    - `coordination_run_id` identifies the exact batch run to notify when the
      sibling finishes. Set both coordination IDs together on a discovery
      request from the coordinator.
    """

    issue: str
    request_id: str
    triggered_by: str
    dry_run: bool = True
    triage_only: bool = False
    force_cve_triage: bool = False
    triggers: dict[str, str] = field(default_factory=dict)
    retry_label: str | None = None
    retry_comment: str | None = None
    config_override: dict[str, Any] | None = None
    bucket: TriageBucket = TriageBucket.STANDARD
    coordination_workflow_id: str | None = None
    coordination_run_id: str | None = None

    @property
    def update_id(self) -> str:
        """Return the Temporal update ID with separate preview and publish scopes."""
        return f"{'preview' if self.dry_run else 'publish'}:{self.request_id}"


async def connect_triage_ingress() -> temporal_client.Client:
    address = os.environ["TEMPORAL_ADDRESS"]
    return await temporal_client.Client.connect(
        address, namespace=os.getenv("TEMPORAL_NAMESPACE", "default"), tls=temporal_tls_config()
    )


async def submit_triage_admission(
    client: temporal_client.Client, intent: TriageIntent, *, receipt_workflow_id: str
) -> dict[str, Any]:
    """Submit and await admission, recovering the original update after a lost response.

    The request receipt stores the ingress run that owns the request. Looking it
    up before starting another update also works after that ingress has closed.
    """
    async with asyncio.timeout(60):
        try:
            owner_run_id = await client.get_workflow_handle(receipt_workflow_id).result()
        except RPCError as error:
            if error.status != RPCStatusCode.NOT_FOUND:
                raise
        else:
            handle = client.get_workflow_handle(triage_issue_workflow_id(intent.issue), run_id=owner_run_id)
            return await handle.get_update_handle(intent.update_id, result_type=dict).result()

        handle = await client.start_update_with_start_workflow(
            "enqueue_and_wait_admission",
            intent,
            id=intent.update_id,
            start_workflow_operation=temporal_client.WithStartWorkflowOperation(
                INGRESS_WORKFLOW,
                intent.issue.strip().upper(),
                id=triage_issue_workflow_id(intent.issue),
                task_queue=os.getenv("TEMPORAL_TRIAGE_CONTROL_QUEUE", CONTROL_QUEUE),
                id_conflict_policy=temporal_common.WorkflowIDConflictPolicy.USE_EXISTING,
            ),
            wait_for_stage=temporal_client.WorkflowUpdateStage.ACCEPTED,
            result_type=dict,
            rpc_timeout=timedelta(seconds=20),
        )
        return await handle.result()


async def submit_triage_intent(
    client: temporal_client.Client,
    intent: TriageIntent,
    *,
    task_queue: str | None = None,
    wait: bool = False,
    retain_result: bool = False,
) -> str | dict[str, Any]:
    """Submit an intent and await triage when wait is true.

    Set retain_result to enable later retrieval for a detached submission.
    """
    returns_result = wait or retain_result
    handle = await client.start_update_with_start_workflow(
        "enqueue_and_wait" if returns_result else "enqueue",
        intent,
        id=intent.update_id,
        start_workflow_operation=temporal_client.WithStartWorkflowOperation(
            INGRESS_WORKFLOW,
            intent.issue.strip().upper(),
            id=triage_issue_workflow_id(intent.issue),
            task_queue=task_queue or os.getenv("TEMPORAL_TRIAGE_CONTROL_QUEUE", CONTROL_QUEUE),
            id_conflict_policy=temporal_common.WorkflowIDConflictPolicy.USE_EXISTING,
        ),
        wait_for_stage=(
            temporal_client.WorkflowUpdateStage.ACCEPTED
            if returns_result
            else temporal_client.WorkflowUpdateStage.COMPLETED
        ),
        result_type=dict if returns_result else str,
        rpc_timeout=timedelta(seconds=20),
    )
    return "accepted" if retain_result and not wait else await handle.result()
