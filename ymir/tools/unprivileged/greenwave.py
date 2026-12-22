import json
import logging
from typing import Any, Literal
from urllib.parse import quote as urlquote
from xml.etree.ElementTree import ParseError

import aiohttp
from beeai_framework.context import RunContext
from beeai_framework.emitter import Emitter
from beeai_framework.tools import StringToolOutput, ToolError, ToolRunOptions
from pydantic import BaseModel, Field

from ymir.common.constants import AIOHTTP_TIMEOUT, YMIR_USER_AGENT
from ymir.common.http_utils import aiohttp_get_with_retries
from ymir.common.junit import JunitStreamParser, JunitSuite
from ymir.tools.base import CloneableTool as Tool
from ymir.tools.unprivileged.testing_farm_results import (
    RESULTS_FILE_MAX_BYTES,
    RESULTS_FILE_TIMEOUT,
    RESULTS_FILE_TOOL_TIMEOUT_SECONDS,
    ResultsFileCache,
    artifact_get,
    results_urls,
)

TESTING_FARM_ARTIFACTS_URL = "https://artifacts.osci.redhat.com/testing-farm"

logger = logging.getLogger(__name__)

TESTCASES_PER_PAGE = 100
MAX_TESTCASES_PER_PAGE = 500
MESSAGE_MAX_CHARS = 1000

GREENWAVE_URL = "https://gating-status.osci.redhat.com"


class FetchGreenWaveInput(BaseModel):
    nvr: str = Field(description="NVR (Name-Version-Release) of the build to check gating status for")


class FetchGreenWaveTool(Tool[FetchGreenWaveInput, ToolRunOptions, StringToolOutput]):
    """
    Tool to fetch the gating status page from GreenWave Monitor for a given build NVR.
    The page contains OSCI gating test results that determine whether a build can be
    added to a compose and erratum.
    """

    name = "fetch_greenwave"  # type: ignore
    timeout = 120
    description = (  # type: ignore
        "Fetch the OSCI gating status page from GreenWave Monitor for a given build NVR. "
        "Returns the HTML content of the gating status page which contains test results "
        "and their pass/fail status. Use this to determine if gating tests have passed."
    )
    input_schema = FetchGreenWaveInput  # type: ignore

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "greenwave", self.name],
            creator=self,
        )

    async def _run(
        self,
        input: FetchGreenWaveInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        url = f"{GREENWAVE_URL}/query?nvr={urlquote(input.nvr)}"
        logger.info("Fetching GreenWave gating status from %s", url)

        try:
            async with (
                aiohttp.ClientSession(
                    timeout=AIOHTTP_TIMEOUT, headers={"User-Agent": YMIR_USER_AGENT}
                ) as session,
                aiohttp_get_with_retries(session, url) as response,
            ):
                if response.status == 200:
                    html = await response.text()
                    return StringToolOutput(result=html)
                text = await response.text()
                logger.error(
                    "GreenWave request failed with status %d: %s",
                    response.status,
                    text,
                )
                return StringToolOutput(
                    result=f"Failed to fetch GreenWave gating status (HTTP {response.status}): {text}"
                )
        except (aiohttp.ClientError, TimeoutError) as e:
            # Here we handle ClientError as ToolError, because it signals
            # networking issues. Error statuses are handled above by StringToolOutput
            raise ToolError(f"Failed to fetch GreenWave gating status: {e}") from e
        except Exception as e:
            logger.error("Error fetching GreenWave gating status: %s", e)
            return StringToolOutput(result=f"Error fetching GreenWave gating status: {e}")


def _suites_as_json(parser: JunitStreamParser, suites: list[JunitSuite], offset: int, limit: int) -> str:
    """Compact JSON of the retained testcases' name, classname (when present) and status, with the per-suite
    counts of all testcases. The message, cut to MESSAGE_MAX_CHARS, is included for failures only.
    system-out is left out, since it is most of the file's size."""
    retained = sum(len(suite.testcases) for suite in suites)
    payload: dict[str, Any] = {
        "suites": [
            {
                "name": suite.name,
                "counts": suite.counts,
                "testcases": [
                    {
                        **({"classname": case.classname} if case.classname else {}),
                        "name": case.name,
                        "status": case.status,
                        **({"message": case.message} if case.message else {}),
                    }
                    for case in suite.testcases
                ],
            }
            for suite in suites
        ],
        "matching_testcases": parser.matching,
        "offset": offset,
    }
    if offset + retained < parser.matching:
        payload["next_offset"] = offset + retained
    return json.dumps(payload, separators=(",", ":"))


class FetchTestingFarmResultsInput(BaseModel):
    artifact_url: str = Field(
        description=(
            "Base artifact URL for a Testing Farm run, e.g. "
            "https://artifacts.osci.redhat.com/testing-farm/<uuid>. "
            "Can also be a full URL to a specific file such as results-junit.xml."
        )
    )
    status: Literal["all", "failed"] = Field(
        default="all",
        description='"failed" lists only the failed and errored testcases; the counts still cover all.',
    )
    offset: int = Field(default=0, ge=0, description="Skip this many matching testcases (for paging).")
    limit: int = Field(
        default=TESTCASES_PER_PAGE,
        ge=1,
        le=MAX_TESTCASES_PER_PAGE,
        description="How many testcases to return. When more match, the result has next_offset.",
    )


class FetchTestingFarmResultsTool(Tool[FetchTestingFarmResultsInput, ToolRunOptions, StringToolOutput]):
    """
    Fetches test results from a Testing Farm artifact URL.
    Retrieves results-junit.xml to show which individual tests passed, failed, or errored.
    """

    name = "fetch_testing_farm_results"  # type: ignore
    timeout = 120
    description = (  # type: ignore
        "Fetch individual test results from a Testing Farm artifact URL. "
        "Given a base artifact URL (e.g. from a GreenWave NEEDS_INSPECTION/FAILED/WAIVED result "
        "or from a GitLab MR pipeline job), retrieves the results-junit.xml file which lists "
        "each individual test case and its outcome (passed, failed, error). "
        'Returns JSON: {"suites": [{"name", "counts": {status: n}, "testcases": [{"classname" (when '
        'present), "name", "status", "message" (failures only, cut)}]}], "matching_testcases", "offset", '
        '"next_offset" (when more remain)}. At most "limit" testcases are listed; page with "offset", or '
        'use status="failed" to skip passed ones. To look for specific text use search_testing_farm_results. '
        "Use this to find out which specific tests failed inside a tier* job."
    )
    input_schema = FetchTestingFarmResultsInput  # type: ignore

    def __init__(
        self, options: dict[str, Any] | None = None, results_cache: ResultsFileCache | None = None
    ) -> None:
        super().__init__(options=options)
        # With a cache, the full file is kept on disk for later searches instead of being streamed and dropped
        self._results_cache = results_cache
        if results_cache is not None:
            self.timeout = RESULTS_FILE_TOOL_TIMEOUT_SECONDS

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "testing_farm", self.name],
            creator=self,
        )

    async def _run(
        self,
        input: FetchTestingFarmResultsInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        urls_to_try = results_urls(input.artifact_url)
        if urls_to_try is None:
            return StringToolOutput(
                result=f"Invalid artifact URL: {input.artifact_url}. "
                "Only URLs from artifacts.osci.redhat.com are allowed."
            )

        def new_parser() -> JunitStreamParser:
            return JunitStreamParser(
                statuses=frozenset({"failed", "error"}) if input.status == "failed" else None,
                offset=input.offset,
                limit=input.limit,
                max_message_chars=MESSAGE_MAX_CHARS,
            )

        if self._results_cache is not None:
            try:
                async with aiohttp.ClientSession(timeout=RESULTS_FILE_TIMEOUT) as session:
                    return await self._summary_from_cache(session, input.artifact_url, new_parser(), input)
            except Exception as e:
                logger.exception("Reading %s from the results cache failed", input.artifact_url)
                return StringToolOutput(result=f"Error reading {input.artifact_url}: {type(e).__name__}: {e}")
        async with aiohttp.ClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            for url in urls_to_try:
                logger.info("Fetching Testing Farm results from %s", url)
                try:
                    async with artifact_get(session, url) as response:
                        if response.status == 200:
                            # Parse as the body streams in, so the file is never held in memory whole.
                            # iter_chunked, not read(n): read(n) returns only the first buffered chunk.
                            parser = new_parser()
                            size = 0
                            async for chunk in response.content.iter_chunked(64 * 1024):
                                size += len(chunk)
                                if size > RESULTS_FILE_MAX_BYTES:
                                    raise ValueError(f"results file is over {RESULTS_FILE_MAX_BYTES} bytes")
                                parser.feed(chunk)
                            suites = parser.close()
                            return StringToolOutput(
                                result=_suites_as_json(parser, suites, input.offset, input.limit)
                            )
                        logger.warning("Got HTTP %d for %s", response.status, url)
                except ParseError as e:
                    logger.warning("Not a JUnit results file: %s (%s)", url, e)
                except Exception as e:
                    logger.warning("Error fetching %s: %s", url, e)

        return StringToolOutput(
            result=f"Could not fetch test results from {input.artifact_url} — tried {urls_to_try}"
        )

    async def _summary_from_cache(
        self,
        session: aiohttp.ClientSession,
        artifact_url: str,
        parser: JunitStreamParser,
        input: FetchTestingFarmResultsInput,
    ) -> StringToolOutput:
        path = await self._results_cache.file_for(session, artifact_url)
        if path is None:
            return StringToolOutput(result=f"Could not fetch test results from {artifact_url}")
        parser = JunitStreamParser()
        try:
            with path.open("rb") as file:
                for chunk in iter(lambda: file.read(64 * 1024), b""):
                    parser.feed(chunk)
            suites = parser.close()
            return StringToolOutput(result=_suites_as_json(parser, suites, input.offset, input.limit))
        except ParseError as e:
            return StringToolOutput(result=f"Results file of {artifact_url} is not valid JUnit XML: {e}")
