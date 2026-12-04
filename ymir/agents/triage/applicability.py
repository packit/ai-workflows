"""Pydantic AI applicability agent used by triage."""

from beeai_framework.tools import Tool
from pydantic_ai import Agent, PromptedOutput
from pydantic_ai.capabilities import Instrumentation

from ymir.agents.cve_applicability_agent import _applicability_tools
from ymir.agents.triage.pydantic_agent import adapt_tool
from ymir.agents.utils import get_agent_execution_config
from ymir.common.models import AssessedApplicabilityResult


def create_triage_applicability_agent(
    gateway_tools: list[Tool],
    local_tool_options: dict,
    *,
    model=None,
    tools=None,
    capabilities=(),
    deps_type=None,
) -> Agent:
    return Agent(
        model,
        name="ApplicabilityAgent",
        deps_type=deps_type,
        output_type=PromptedOutput(AssessedApplicabilityResult),
        instructions="You are a Red Hat security analyst.",
        retries=get_agent_execution_config()["max_retries_per_step"],
        capabilities=[Instrumentation(), *capabilities],
        tools=tools
        if tools is not None
        else [adapt_tool(tool) for tool in _applicability_tools(gateway_tools, local_tool_options)],
    )
