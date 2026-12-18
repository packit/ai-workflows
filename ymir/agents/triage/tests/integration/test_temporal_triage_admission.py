"""Exercise shared pod admission ordering against Temporal."""

import os
from uuid import uuid4

import pytest
from temporalio.client import Client
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from ymir.agents.triage.admission import (
    AdmissionAttempt,
    AdmissionDecision,
    AdmissionResult,
    TriagePodAdmissionWorkflow,
)

ADDRESS = os.getenv("TEMPORAL_TEST_ADDRESS")
pytestmark = pytest.mark.skipif(not ADDRESS, reason="Set TEMPORAL_TEST_ADDRESS to a local Temporal server")


@pytest.mark.asyncio
async def test_admission_prioritizes_waiters_and_releases_failed_or_cancelled_attempts():
    client = await Client.connect(ADDRESS)
    token = uuid4().hex
    queue = f"triage-admission-test-{token}"
    runner = SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules(
            TriagePodAdmissionWorkflow.__module__
        )
    )
    async with Worker(
        client, task_queue=queue, workflows=[TriagePodAdmissionWorkflow], workflow_runner=runner
    ):
        handle = await client.start_workflow(
            TriagePodAdmissionWorkflow.run, id=f"triage-admission-{token}", task_queue=queue
        )
        try:

            async def acquire(pod, attempt, priority=False):
                return await handle.execute_update(
                    TriagePodAdmissionWorkflow.acquire, AdmissionAttempt(pod, attempt, priority)
                )

            async def finish(pod, attempt, created):
                await handle.execute_update("finish", AdmissionResult(pod, attempt, created))

            # A full pool makes the first standard request retry. Later priority
            # requests must jump ahead, retaining FIFO order within each class.
            assert await acquire("standard-1", "s1-first") == AdmissionDecision.CREATE
            assert await acquire("standard-2", "s2-first") == AdmissionDecision.WAIT
            assert await acquire("priority-1", "p1-first", True) == AdmissionDecision.WAIT
            assert await acquire("priority-2", "p2-first", True) == AdmissionDecision.WAIT
            assert await acquire("standard-cancelled", "sc-first") == AdmissionDecision.WAIT
            await handle.signal("cancel", "standard-cancelled")
            await finish("standard-1", "s1-first", False)
            assert await acquire("standard-1", "s1-retry") == AdmissionDecision.WAIT
            assert await acquire("priority-2", "p2-retry", True) == AdmissionDecision.WAIT
            assert await acquire("priority-1", "p1-retry", True) == AdmissionDecision.CREATE

            # Cancelling the owner does not release its create slot until its
            # attempt finishes, so another create cannot race with it.
            await handle.signal("cancel", "priority-1")
            assert await acquire("priority-2", "p2-next", True) == AdmissionDecision.WAIT
            await finish("priority-1", "p1-retry", False)
            assert await acquire("priority-2", "p2-granted", True) == AdmissionDecision.CREATE
            await finish("priority-2", "p2-granted", True)

            assert await acquire("standard-2", "s2-retry") == AdmissionDecision.WAIT
            assert await acquire("standard-1", "s1-granted") == AdmissionDecision.CREATE
            assert await acquire("priority-2", "p2-readiness-retry", True) == AdmissionDecision.CREATED
            await finish("standard-1", "s1-granted", True)
            assert await acquire("standard-2", "s2-granted") == AdmissionDecision.CREATE
            await finish("standard-2", "s2-granted", True)
            assert await acquire("new-standard", "new-first") == AdmissionDecision.CREATE
            await finish("new-standard", "new-first", True)
        finally:
            await handle.terminate()
