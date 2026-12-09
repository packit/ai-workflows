import pytest
from flexmock import flexmock
from temporalio.exceptions import ApplicationError

from ymir.agents.triage import ingress
from ymir.agents.triage.client import TriageIntent


def sponsored(**overrides):
    values = {
        "issue": "RHEL-1",
        "request_id": "sibling",
        "triggered_by": "discovery",
        "coordination_workflow_id": "package-stream/test",
        "coordination_run_id": "run-1",
    }
    values.update(overrides)
    return TriageIntent(**values)


@pytest.mark.parametrize(
    "overrides",
    [
        {"coordination_run_id": None},
        {"coordination_workflow_id": None},
        {"triggered_by": "user"},
    ],
)
def test_sponsored_intent_requires_exact_discovery_run(overrides):
    controller = ingress.TriageIngressWorkflow("RHEL-1")
    with pytest.raises(ApplicationError):
        controller.validate_intent(sponsored(**overrides))


def test_sponsored_intent_queues_behind_active_triage_to_report_completion():
    controller = ingress.TriageIngressWorkflow("RHEL-1")
    existing = TriageIntent("RHEL-1", "existing", "discovery")
    sibling = sponsored()
    assert controller.enqueue(existing) == "accepted"
    assert controller.enqueue(existing) == "coalesced"
    assert controller.enqueue(sibling) == "accepted"
    assert list(controller.pending) == [existing, sibling]


@pytest.mark.asyncio
async def test_sibling_completion_signals_exact_run():
    signals = []

    class Handle:
        async def signal(self, name, *, args):
            signals.append((name, args))

    handle = Handle()
    flexmock(ingress.workflow).should_receive("get_external_workflow_handle").with_args(
        "package-stream/test", run_id="run-1"
    ).and_return(handle).once()
    await ingress._notify_sibling_finished(sponsored(), None)
    assert signals == [("sibling_finished", ["RHEL-1", None])]
