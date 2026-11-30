import asyncio

import httpx
import pytest
from flexmock import flexmock

import ymir.common.utils as utils
from ymir.common.utils import _is_connection_error, mcp_tools


async def _noop(*_args, **_kwargs):
    pass


class _SSEContextManager:
    def __init__(self, error=None, wrap_body_error=False):
        self.error = error
        self.wrap_body_error = wrap_body_error

    async def __aenter__(self):
        if self.error:
            raise self.error
        return flexmock(), flexmock()

    async def __aexit__(self, _exc_type, error, _traceback):
        if error and self.wrap_body_error:
            raise ExceptionGroup("SSE task group", [error])
        return False


class _SessionContextManager:
    async def __aenter__(self):
        session = flexmock()
        session.should_receive("initialize").and_return(_noop())
        return session

    async def __aexit__(self, *_args):
        return False


@pytest.mark.parametrize(
    "error,expected",
    [
        (httpx.ConnectError("refused"), True),
        (ConnectionError("reset"), True),
        (OSError("network unreachable"), True),
        (ValueError("bad value"), False),
        (ExceptionGroup("nested", [httpx.ConnectError("refused")]), True),
        (ExceptionGroup("nested", [ValueError("bad value")]), False),
    ],
)
def test_is_connection_error(error, expected):
    assert _is_connection_error(error) is expected


@pytest.mark.asyncio
async def test_mcp_tools_retries_connection_errors():
    tools = [flexmock(name="example")]
    flexmock(utils).should_receive("sse_client").twice().and_return(
        _SSEContextManager(httpx.ConnectError("refused"))
    ).and_return(_SSEContextManager())
    flexmock(utils).should_receive("ClientSession").and_return(_SessionContextManager())
    flexmock(utils.MCPTool).should_receive("from_session").and_return(_return(tools))
    flexmock(asyncio).should_receive("sleep").once().with_args(0.1).replace_with(_noop)

    async with mcp_tools("http://gateway.test/sse", retry_delay=0.1) as available:
        assert available == tools


@pytest.mark.asyncio
async def test_mcp_tools_does_not_retry_caller_errors():
    error = ValueError("caller failed")
    flexmock(utils).should_receive("sse_client").once().and_return(_SSEContextManager(wrap_body_error=True))
    flexmock(utils).should_receive("ClientSession").and_return(_SessionContextManager())
    flexmock(utils.MCPTool).should_receive("from_session").and_return(_return([]))
    flexmock(asyncio).should_receive("sleep").never()

    with pytest.raises(ValueError) as raised:
        async with mcp_tools("http://gateway.test/sse"):
            raise error

    assert raised.value is error


async def _return(value):
    return value
