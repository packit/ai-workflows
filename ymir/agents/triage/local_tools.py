"""Run triage's model-directed local tools in a credential-free sidecar."""

from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from pydantic import TypeAdapter
from pydantic_ai import ModelRetry

from ymir.agents.triage.pydantic_agent import invoke_pydantic_tool
from ymir.common.config import rhel_config_override
from ymir.tools.unprivileged.commands import RunShellCommandTool
from ymir.tools.unprivileged.text import SearchTextTool, ViewTool
from ymir.tools.unprivileged.version_mapper import VersionMapperTool

TOOLS = {tool.name: tool for tool in (RunShellCommandTool, ViewTool, SearchTextTool, VersionMapperTool)}


async def _invoke(request: web.Request) -> web.Response:
    payload = await request.json()
    tool = TOOLS.get(payload["name"])
    if tool is None:
        return web.json_response({"retry": "Unknown local tool"}, status=400)
    options = {}
    if directory := payload.get("working_directory"):
        options["working_directory"] = Path(directory)
    try:
        with rhel_config_override(payload.get("config_override")):
            result = await invoke_pydantic_tool(tool(options=options), **payload["arguments"])
    except ModelRetry as error:
        return web.json_response({"retry": str(error)}, status=400)
    return web.json_response({"result": TypeAdapter(Any).dump_python(result, mode="json")})


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_post("/invoke", _invoke)
    return app


async def call_local_tool(
    url: str,
    name: str,
    arguments: dict[str, Any],
    working_directory: str | None,
    config_override: dict | None,
) -> Any:
    async with (
        aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None)) as session,
        session.post(
            url,
            json={
                "name": name,
                "arguments": arguments,
                "working_directory": working_directory,
                "config_override": config_override,
            },
        ) as response,
    ):
        if response.status == 400:
            raise ModelRetry((await response.json())["retry"])
        response.raise_for_status()
        return (await response.json())["result"]


if __name__ == "__main__":
    web.run_app(create_app(), host="127.0.0.1", port=8001)
