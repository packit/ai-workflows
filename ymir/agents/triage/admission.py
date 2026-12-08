"""Serialize execution-pod creation attempts across triage issue workflows."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum

from opentelemetry import context
from temporalio import workflow
from temporalio.client import Client, WithStartWorkflowOperation
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.service import RPCError, RPCStatusCode

_RPC_TIMEOUT = timedelta(seconds=20)
# Capacity attempts normally retry every 15 seconds. Expire waiters after
# missed retries so a terminated workflow cannot block the rest of the queue.
_WAITER_TTL_NS = 180_000_000_000
# Leave time for acquire and finish within the claim and for finish within
# the provisioning activity's heartbeat timeout.
CREATE_ATTEMPT_TIMEOUT_SECONDS = 50
_CLAIM_TTL_NS = 120_000_000_000
_CREATED_TTL_NS = 18_000_000_000_000


@dataclass(frozen=True)
class AdmissionAttempt:
    pod_name: str
    attempt_id: str
    priority: bool


@dataclass(frozen=True)
class AdmissionResult:
    pod_name: str
    attempt_id: str
    created: bool


class AdmissionDecision(StrEnum):
    WAIT = "wait"
    CREATE = "create"
    CREATED = "created"


@dataclass(frozen=True)
class _Waiter:
    pod_name: str
    priority: bool
    expires_ns: int


@dataclass
class _AdmissionState:
    waiters: list[_Waiter] = field(default_factory=list)
    created: dict[str, int] = field(default_factory=dict)


@workflow.defn
class TriagePodAdmissionWorkflow:
    """Give the head waiter one creation attempt, leaving pod limits to the provisioner."""

    @workflow.init
    def __init__(self, state: _AdmissionState | None = None):
        state = state or _AdmissionState()
        self.waiting = {waiter.pod_name: waiter for waiter in state.waiters}
        self.created = state.created
        self.claim: AdmissionAttempt | None = None
        self.claim_deadline_ns = 0

    def _expire(self, now: int) -> None:
        if self.claim_deadline_ns <= now:
            self.claim = None
        self.waiting = {name: waiter for name, waiter in self.waiting.items() if waiter.expires_ns > now}
        self.created = {name: expiry for name, expiry in self.created.items() if expiry > now}

    @workflow.update
    def acquire(self, attempt: AdmissionAttempt) -> AdmissionDecision:
        now = workflow.time_ns()
        self._expire(now)
        if attempt.pod_name in self.created:
            # The original attempt already created the pod. A retry may resume
            # waiting for readiness even while every pod slot is occupied.
            return AdmissionDecision.CREATED
        self.waiting[attempt.pod_name] = _Waiter(attempt.pod_name, attempt.priority, now + _WAITER_TTL_NS)
        if self.claim is not None:
            return AdmissionDecision.CREATE if self.claim == attempt else AdmissionDecision.WAIT

        head = next((waiter for waiter in self.waiting.values() if waiter.priority), None)
        if head is None:
            head = next(iter(self.waiting.values()))
        if head.pod_name != attempt.pod_name:
            return AdmissionDecision.WAIT
        self.claim = attempt
        self.claim_deadline_ns = now + _CLAIM_TTL_NS
        return AdmissionDecision.CREATE

    @workflow.update
    def finish(self, result: AdmissionResult) -> None:
        if self.claim is None or (self.claim.pod_name, self.claim.attempt_id) != (
            result.pod_name,
            result.attempt_id,
        ):
            return
        self.claim = None
        if result.created and self.waiting.pop(result.pod_name, None) is not None:
            self.created[result.pod_name] = workflow.time_ns() + _CREATED_TTL_NS

    @workflow.signal
    def cancel(self, pod_name: str) -> None:
        self.waiting.pop(pod_name, None)
        self.created.pop(pod_name, None)
        # An in-flight create can still be running. The owner releases its claim
        # when it finishes, or the claim expires if the worker was lost.

    @workflow.run
    async def run(self, _state: _AdmissionState | None = None) -> None:
        await workflow.wait_condition(
            lambda: (
                self.claim is None
                and workflow.info().is_continue_as_new_suggested()
                and workflow.all_handlers_finished()
            )
        )
        self._expire(workflow.time_ns())
        workflow.continue_as_new(_AdmissionState(list(self.waiting.values()), self.created))


@contextmanager
def _without_issue_trace():
    token = context.attach(context.Context())
    try:
        yield
    finally:
        context.detach(token)


class TriagePodAdmissionClient:
    def __init__(self, client: Client, queue: str):
        self.client = client
        self.queue = queue
        self.workflow_id = f"triage-pod-admission/{queue}"

    async def acquire(self, attempt: AdmissionAttempt) -> AdmissionDecision:
        with _without_issue_trace():
            return await self.client.execute_update_with_start_workflow(
                TriagePodAdmissionWorkflow.acquire,
                attempt,
                start_workflow_operation=WithStartWorkflowOperation(
                    TriagePodAdmissionWorkflow.run,
                    id=self.workflow_id,
                    task_queue=self.queue,
                    id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                ),
                rpc_timeout=_RPC_TIMEOUT,
            )

    async def finish(self, result: AdmissionResult) -> None:
        with _without_issue_trace():
            await self.client.get_workflow_handle(self.workflow_id).execute_update(
                TriagePodAdmissionWorkflow.finish, result, rpc_timeout=_RPC_TIMEOUT
            )

    async def cancel(self, pod_name: str) -> None:
        with _without_issue_trace():
            try:
                await self.client.get_workflow_handle(self.workflow_id).signal(
                    TriagePodAdmissionWorkflow.cancel, pod_name, rpc_timeout=_RPC_TIMEOUT
                )
            except RPCError as error:
                if error.status != RPCStatusCode.NOT_FOUND:
                    raise
