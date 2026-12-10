import logging
import os
from enum import Enum, auto
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import aiohttp
from beeai_framework.context import RunContext
from beeai_framework.emitter import Emitter
from beeai_framework.tools import StringToolOutput, ToolError, ToolRunOptions
from pydantic import BaseModel, Field

from ymir.common.constants import AIOHTTP_TIMEOUT, GITLAB_API_URL, YMIR_USER_AGENT
from ymir.common.http_utils import aiohttp_get_with_retries
from ymir.tools.base import CloneableTool as Tool
from ymir.tools.base import tool_error_context
from ymir.tools.constants import RULES_NAMESPACE
from ymir.tools.privileged.shared_rules import SHARED_RULES_REPO

logger = logging.getLogger(__name__)

# The tool reports a missing file as ordinary text, so the string is a contract:
# callers must classify output before parsing it. Fetch failures raise instead,
# so an error can never be mistaken for file content.
RULES_NOT_FOUND_PREFIX = "No maintainer rules found"

# Path to a local AGENTS.md that replaces the package's published rules, so
# maintainers can try rules out (e.g. with ``ymir triage --rules-file``) before
# pushing them to the rules repository. A relative path is resolved against
# GIT_REPO_BASEPATH, the directory the CLI shares with the gateway container.
LOCAL_RULES_FILE_ENV = "LOCAL_RULES_FILE"
DEFAULT_RULES_FILE = "AGENTS.md"


def get_local_rules_file() -> Path | None:
    """Return the configured local rules file, or None when none is configured."""
    value = os.getenv(LOCAL_RULES_FILE_ENV, "").strip()
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        path = Path(os.getenv("GIT_REPO_BASEPATH", ".")) / path
    return path


def _uses_local_rules_file(package: str, file_path: str) -> bool:
    """Only a package's own AGENTS.md is replaced; shared rules still come from GitLab."""
    return package != SHARED_RULES_REPO and PurePosixPath(file_path) == PurePosixPath(DEFAULT_RULES_FILE)


class RulesOutcome(Enum):
    """How ``get_maintainer_rules`` reported the requested file."""

    CONTENT = auto()
    NOT_FOUND = auto()


def classify_rules_output(raw: object) -> RulesOutcome:
    """Classify ``get_maintainer_rules`` output before treating it as file content."""
    if isinstance(raw, str) and raw.startswith(RULES_NOT_FOUND_PREFIX):
        return RulesOutcome.NOT_FOUND
    return RulesOutcome.CONTENT


class MaintainerRulesInput(BaseModel):
    package: str = Field(description="Name of the CentOS Stream package to fetch maintainer rules for")
    file_path: str = Field(
        default="AGENTS.md",
        description="Path to the file to fetch from the rules repository (default: AGENTS.md)",
    )


class MaintainerRulesTool(Tool[MaintainerRulesInput, ToolRunOptions, StringToolOutput]):
    name = "get_maintainer_rules"
    timeout = 120
    description = (
        "Fetch maintainer-defined rules and guidelines for a package from its rules repository. "
        "Returns the content of the requested file (default: AGENTS.md) from "
        "gitlab.com/redhat/centos-stream/rules/<package>. "
        "If no rules repository or file exists for the package, returns a 'not found' message. "
        "Use this after identifying the package name to get maintainer context before investigation."
    )
    input_schema = MaintainerRulesInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "rules", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: MaintainerRulesInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        local_file = get_local_rules_file()
        if local_file is not None and _uses_local_rules_file(tool_input.package, tool_input.file_path):
            logger.warning(
                "Using local maintainer rules from %s for package %s instead of the rules repository",
                local_file,
                tool_input.package,
            )
            try:
                return StringToolOutput(result=local_file.read_text(encoding="utf-8"))
            except OSError as e:
                raise ToolError(f"Cannot read local maintainer rules file {local_file}: {e}") from e

        project_path = quote(f"{RULES_NAMESPACE}/{tool_input.package}", safe="")
        file_path = quote(tool_input.file_path, safe="")
        url = f"{GITLAB_API_URL}/projects/{project_path}/repository/files/{file_path}/raw?ref=main"

        headers: dict[str, str] = {"User-Agent": YMIR_USER_AGENT}
        if token := os.getenv("GITLAB_TOKEN"):
            headers["PRIVATE-TOKEN"] = token

        with tool_error_context(
            f"Failed to fetch maintainer rules for {tool_input.package}",
            package=tool_input.package,
            file_path=tool_input.file_path,
        ):
            try:
                async with (
                    aiohttp.ClientSession(timeout=AIOHTTP_TIMEOUT) as session,
                    aiohttp_get_with_retries(session, url, headers=headers) as response,
                ):
                    if response.status == 200:
                        return StringToolOutput(result=await response.text())
                    if response.status == 404:
                        return StringToolOutput(
                            result=f"{RULES_NOT_FOUND_PREFIX} for package '{tool_input.package}' "
                            f"(file '{tool_input.file_path}' not found in rules repository)."
                        )
                    text = await response.text()
                    raise ToolError(
                        f"Unexpected HTTP status {response.status} while fetching "
                        f"maintainer rules for {tool_input.package}: {text}"
                    )
            except TimeoutError as e:
                raise ToolError("Timeout while fetching maintainer rules") from e
