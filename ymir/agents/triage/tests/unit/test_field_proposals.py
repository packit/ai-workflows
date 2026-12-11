from types import SimpleNamespace

import pytest
from flexmock import flexmock
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from temporalio.exceptions import ApplicationError

from ymir.agents.triage import analysis, publication
from ymir.agents.triage.agent import TriageState
from ymir.agents.triage.analysis import TriageAnalysisRequest, TriageAnalysisResult
from ymir.common.models import AlreadyFixedData, NotAffectedData, RebaseData, Resolution, TriageOutputSchema
from ymir.tools.privileged.jira import SetJiraFieldsToolInput


@pytest.mark.parametrize("resolution", [Resolution.REBASE, Resolution.BACKPORT, Resolution.REBUILD])
def test_proposals_are_selected_from_initial_fix_result(resolution):
    proposal = {"issue_key": "RHEL-1", "severity": "Moderate"}
    answer = flexmock(output=flexmock(resolution=resolution))
    answer.should_receive("new_messages").and_return(
        [ModelRequest(parts=[ToolReturnPart("set_jira_fields", proposal)])]
    )
    assert analysis._eligible_jira_fields(answer, "RHEL-1") == (SetJiraFieldsToolInput(**proposal),)


def test_proposals_are_not_selected_for_initial_non_fix_result():
    answer = flexmock(output=flexmock(resolution=Resolution.NOT_AFFECTED))
    answer.should_receive("new_messages").never()
    assert analysis._eligible_jira_fields(answer, "RHEL-1") == ()


def test_proposals_for_other_issues_are_filtered():
    answer = flexmock(output=flexmock(resolution=Resolution.REBASE))
    answer.should_receive("new_messages").and_return(
        [
            ModelRequest(
                parts=[
                    ToolReturnPart("set_jira_fields", {"issue_key": "RHEL-2", "severity": "Important"}),
                    ToolReturnPart("set_jira_fields", {"issue_key": "RHEL-1", "severity": "Moderate"}),
                ]
            )
        ]
    )
    assert analysis._eligible_jira_fields(answer, "RHEL-1") == (
        SetJiraFieldsToolInput(issue_key="RHEL-1", severity="Moderate"),
    )


@pytest.mark.asyncio
async def test_initial_rebase_proposals_survive_verified_already_fixed(monkeypatch):
    proposal = {"issue_key": "RHEL-1", "severity": "Moderate"}
    initial = TriageOutputSchema(
        resolution=Resolution.REBASE,
        data=RebaseData(package="sample", version="2.0", jira_issue="RHEL-1"),
    )
    answer = flexmock(output=initial, usage=None)
    answer.should_receive("new_messages").and_return(
        [ModelRequest(parts=[ToolReturnPart("set_jira_fields", proposal)])]
    )

    async def run_model(*_args, **_kwargs):
        return answer

    async def execute(fn, *args):
        if fn == analysis.read_eligibility:
            return None
        if fn == analysis.prepare_publication_analysis:
            return args[0], "prompt", None
        if fn == analysis.verify_existing_build:
            state = args[0]
            state.triage_result = TriageOutputSchema(
                resolution=Resolution.ALREADY_FIXED,
                data=AlreadyFixedData(jira_issue="RHEL-1", package="sample", explanation="Verified build"),
            )
            return state
        raise AssertionError(f"Unexpected activity: {fn}")

    monkeypatch.setattr(analysis, "triage_model_agent", flexmock(run=run_model), raising=False)
    flexmock(analysis.workflow).should_receive("info").and_return(
        SimpleNamespace(parent=SimpleNamespace(workflow_id="triage/RHEL-1", run_id="parent"))
    )
    flexmock(analysis).should_receive("_execute").replace_with(execute)
    flexmock(analysis.triage).should_receive("apply_cve_eligibility").and_return("run_triage_analysis")
    flexmock(analysis.triage).should_receive("apply_triage_output").replace_with(
        lambda state, output: setattr(state, "triage_result", output)
    )
    flexmock(analysis.triage).should_receive("next_after_triage_output").and_return("verify_already_fixed")

    result = await analysis.TriageAnalysisWorkflow().run(TriageAnalysisRequest("RHEL-1", {}, 1))
    assert result.state.triage_result.resolution == Resolution.ALREADY_FIXED
    assert result.jira_fields == (SetJiraFieldsToolInput(**proposal),)


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", [Resolution.ALREADY_FIXED, Resolution.NOT_AFFECTED])
@pytest.mark.parametrize("dry_run", [False, True])
async def test_eligible_proposals_survive_later_verification(resolution, dry_run):
    proposal = SetJiraFieldsToolInput(issue_key="RHEL-1", severity="Moderate")
    data = (
        AlreadyFixedData(jira_issue="RHEL-1", package="sample", explanation="Verified build")
        if resolution == Resolution.ALREADY_FIXED
        else NotAffectedData(jira_issue="RHEL-1", explanation="Verified applicability")
    )
    state = TriageState(
        jira_issue="RHEL-1", triage_result=TriageOutputSchema(resolution=resolution, data=data)
    )
    other = SetJiraFieldsToolInput(issue_key="RHEL-2", severity="Important")
    result = TriageAnalysisResult(state, False, jira_fields=(other, proposal, proposal))
    request = publication.TriagePublicationRequest(TriageAnalysisRequest("RHEL-1", {}, 1), "request", dry_run)
    writes = []

    async def child(*_args, **_kwargs):
        return result

    async def execute(fn, *args, **_kwargs):
        if fn == publication.read_publication_inputs:
            return publication.PublicationInputs([], "New", dry_run)
        writes.append((fn, args))
        return None

    flexmock(publication.workflow).should_receive("info").and_return(
        SimpleNamespace(workflow_id="triage/RHEL-1")
    )
    flexmock(publication.workflow).should_receive("execute_child_workflow").replace_with(child)
    flexmock(publication).should_receive("_run_activity").replace_with(execute)

    await publication._run_request(request, "execution", task_queue="worker")
    updates = [args[1] for fn, args in writes if fn == publication.apply_triage_jira_fields]
    assert updates == ([] if dry_run else [proposal])


@pytest.mark.asyncio
async def test_field_activity_rejects_other_issue_before_gateway():
    request = publication.TriagePublicationRequest(TriageAnalysisRequest("RHEL-1", {}, 1), "request", False)
    flexmock(publication).should_receive("_gateway").never()
    with pytest.raises(ApplicationError, match="does not match"):
        await publication.apply_triage_jira_fields(
            request, SetJiraFieldsToolInput(issue_key="RHEL-2", severity="Important")
        )


@pytest.mark.asyncio
async def test_field_activity_writes_request_issue(monkeypatch):
    request = publication.TriagePublicationRequest(TriageAnalysisRequest("RHEL-1", {}, 1), "request", False)
    calls = []

    class Gateway:
        async def __aenter__(self):
            return []

        async def __aexit__(self, *_args):
            pass

    async def run_tool(name, **kwargs):
        calls.append((name, kwargs))

    monkeypatch.setattr(publication, "_require_writes", lambda: None)
    monkeypatch.setattr(publication, "_gateway", lambda *_args: Gateway())
    monkeypatch.setattr(publication, "run_tool", run_tool)
    await publication.apply_triage_jira_fields(
        request, SetJiraFieldsToolInput(issue_key="RHEL-1", severity="Moderate")
    )
    assert calls == [
        ("set_jira_fields", {"available_tools": [], "issue_key": "RHEL-1", "severity": "Moderate"})
    ]
