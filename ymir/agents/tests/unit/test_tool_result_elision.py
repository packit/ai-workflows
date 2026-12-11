from beeai_framework.backend import (
    AssistantMessage,
    MessageToolCallContent,
    MessageToolResultContent,
    ToolMessage,
    UserMessage,
)

from ymir.agents.reasoning_agent.tool_result_elision import ELIDED_MARKER, elide_stale_tool_results


def _call(call_id: str, tool_name: str, args: str) -> AssistantMessage:
    return AssistantMessage(MessageToolCallContent(id=call_id, tool_name=tool_name, args=args))


def _result(call_id: str, tool_name: str, result: str) -> ToolMessage:
    return ToolMessage(MessageToolResultContent(tool_call_id=call_id, tool_name=tool_name, result=result))


def _result_text(message) -> str:
    return message.get_tool_results()[0].result


def test_older_fetch_results_are_stubbed_with_their_arguments():
    url = "https://artifacts.osci.redhat.com/testing-farm/abc"
    messages = [
        UserMessage("analyze"),
        _call("c1", "fetch_testing_farm_results", f'{{"artifact_url": "{url}"}}'),
        _result("c1", "fetch_testing_farm_results", "10KB of junit"),
        _call("c2", "think", "{}"),
        _result("c2", "think", "thought"),
    ]

    prepared = elide_stale_tool_results(messages, ["fetch_testing_farm_results"])

    stub = _result_text(prepared[2])
    assert stub.startswith(ELIDED_MARKER)
    assert url in stub
    assert "10KB" not in stub
    assert prepared[2].get_tool_results()[0].tool_call_id == "c1"


def test_latest_exchange_keeps_its_full_result():
    messages = [
        UserMessage("analyze"),
        _call("c1", "fetch_testing_farm_results", "{}"),
        _result("c1", "fetch_testing_farm_results", "full output"),
    ]

    prepared = elide_stale_tool_results(messages, ["fetch_testing_farm_results"])

    assert _result_text(prepared[2]) == "full output"


def test_other_tools_are_left_alone_and_stored_messages_are_not_changed():
    messages = [
        _call("c1", "get_jira_details", "{}"),
        _result("c1", "get_jira_details", "jira text"),
        _call("c2", "think", "{}"),
        _result("c2", "think", "thought"),
    ]
    before = [m.get_tool_results()[0].result for m in messages if isinstance(m, ToolMessage)]

    prepared = elide_stale_tool_results(messages, ["fetch_testing_farm_results"])

    assert _result_text(prepared[1]) == "jira text"
    assert [m.get_tool_results()[0].result for m in messages if isinstance(m, ToolMessage)] == before


def test_no_tool_names_returns_messages_unchanged():
    messages = [
        _call("c1", "fetch_testing_farm_results", "{}"),
        _result("c1", "fetch_testing_farm_results", "x"),
    ]

    assert elide_stale_tool_results(messages, []) is messages
