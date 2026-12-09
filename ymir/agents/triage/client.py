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
        return f"{'preview' if self.dry_run else 'publish'}:{self.request_id}"


async def connect_triage_ingress():
    address = os.environ["TEMPORAL_ADDRESS"]
    return await temporal_client.Client.connect(
        address, namespace=os.getenv("TEMPORAL_NAMESPACE", "default"), tls=temporal_tls_config()
    )


async def submit_triage_admission(client, intent: TriageIntent, *, receipt_workflow_id: str) -> dict:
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
    client,
    intent: TriageIntent,
    *,
    task_queue: str | None = None,
    wait: bool = False,
    retain_result: bool = False,
) -> str | dict:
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
