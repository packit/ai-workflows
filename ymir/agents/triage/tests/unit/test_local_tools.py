import json

import pytest
from flexmock import flexmock

from ymir.agents.triage.local_tools import _invoke
from ymir.tools.unprivileged.commands import RunShellCommandTool


@pytest.mark.asyncio
async def test_sidecar_runs_tools_with_shared_working_directory(tmp_path):
    (tmp_path / "hello.txt").write_text("hello from workspace\n")

    async def invoke(name, arguments):
        async def body():
            return {"name": name, "arguments": arguments, "working_directory": str(tmp_path)}

        return await _invoke(flexmock(json=body))

    result = await invoke("run_shell_command", {"command": "cat hello.txt"})
    assert json.loads(result.text)["result"]["stdout"].strip() == "hello from workspace"
    assert (await invoke("not_a_tool", {})).status == 400


@pytest.mark.asyncio
async def test_tls_credentials_require_sidecar(monkeypatch):
    from ymir.agents.triage.analysis import _durable_tool

    monkeypatch.setenv("TEMPORAL_TLS_CLIENT_KEY_PATH", "/etc/temporal-tls/client.key")
    monkeypatch.delenv("YMIR_TRIAGE_LOCAL_TOOLS_URL", raising=False)
    tool = _durable_tool(RunShellCommandTool(), gateway=False)
    context = flexmock(deps=flexmock())
    with pytest.raises(RuntimeError, match="sidecar is required"):
        await tool.function(context, command="true")
