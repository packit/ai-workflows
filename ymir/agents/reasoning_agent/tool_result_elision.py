"""Stub out tool results the agent has already read, so each LLM request stays small.

Only the copy of the history sent to the model is changed. Stored memory keeps the full results.
A result is elided once a later tool exchange exists, so the most recent exchange is always sent
in full. The stub names the tool and its arguments, so the agent can call the tool again if it
needs the detail back.
"""

from collections.abc import Sequence

from beeai_framework.backend import AnyMessage, AssistantMessage, MessageToolResultContent, ToolMessage

ELIDED_MARKER = "[elided]"


def elide_stale_tool_results(messages: list[AnyMessage], tool_names: Sequence[str]) -> list[AnyMessage]:
    """Return messages with results of ``tool_names`` stubbed, except those in the latest tool exchange."""
    if not tool_names:
        return messages

    last_call_index = max(
        (
            index
            for index, message in enumerate(messages)
            if isinstance(message, AssistantMessage) and message.get_tool_calls()
        ),
        default=-1,
    )
    if last_call_index == -1:
        return messages

    args_by_call_id = {
        call.id: call.args
        for message in messages
        if isinstance(message, AssistantMessage)
        for call in message.get_tool_calls()
    }

    prepared: list[AnyMessage] = []
    for index, message in enumerate(messages):
        if index >= last_call_index or not isinstance(message, ToolMessage):
            prepared.append(message)
            continue
        results = message.get_tool_results()
        if not any(result.tool_name in tool_names for result in results):
            prepared.append(message)
            continue
        stubbed = [
            _stub(result, args_by_call_id.get(result.tool_call_id, "{}"))
            if result.tool_name in tool_names
            else result
            for result in results
        ]
        prepared.append(ToolMessage(stubbed, meta=message.meta))
    return prepared


def _stub(result: MessageToolResultContent, args: str) -> MessageToolResultContent:
    text = (
        f"{ELIDED_MARKER} {result.tool_name} result was shown earlier and is no longer in context. "
        f"To see it again, call {result.tool_name} with arguments {args}."
    )
    return MessageToolResultContent(
        tool_call_id=result.tool_call_id,
        tool_name=result.tool_name,
        result=text,
    )
