"""Full Testing Farm results files: a per-run disk cache and a search over the cached files.

The MR testing agent needs more than the per-testcase summary, for example to find a CVE that
is covered by a testcase whose name does not mention the CVE (an upstream test suite's output
does). The full file is downloaded once into a cache directory and searched there, so the agent
can ask again without another download and without the whole file entering its context.
"""

import asyncio
import hashlib
import logging
import os
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from beeai_framework.context import RunContext
from beeai_framework.emitter import Emitter
from beeai_framework.tools import JSONToolOutput, ToolError, ToolRunOptions
from pydantic import BaseModel, Field

from ymir.common.http_utils import aiohttp_get_with_retries
from ymir.common.junit import testcase_status
from ymir.tools.base import CloneableTool as Tool

logger = logging.getLogger(__name__)

TESTING_FARM_ARTIFACTS_HOST = "artifacts.osci.redhat.com"
SEARCH_EXCERPT_CHARS = 300
# Full results files run to ~30MB, which can take longer than the short timeout used for summaries
RESULTS_FILE_TIMEOUT = aiohttp.ClientTimeout(total=300, sock_read=60)
RESULTS_FILE_TOOL_TIMEOUT_SECONDS = 300
SEARCH_EXCERPTS_PER_TESTCASE = 3
# Largest single results file and total size of one run's cache. Overridable for unusually large reports.
RESULTS_FILE_MAX_BYTES = int(os.environ.get("TESTING_FARM_RESULTS_MAX_BYTES", 200 * 1024 * 1024))
RESULTS_CACHE_MAX_BYTES = int(os.environ.get("TESTING_FARM_RESULTS_CACHE_MAX_BYTES", 1024 * 1024 * 1024))
_ROOT_TAGS = ("testsuites", "testsuite")


class DownloadTooLargeError(Exception):
    """A download went over its byte limit."""


def is_artifact_url(url: str) -> bool:
    """Whether url is an HTTPS URL on the Testing Farm artifacts host."""
    parsed = urlparse(url)
    return parsed.netloc == TESTING_FARM_ARTIFACTS_HOST and parsed.scheme == "https"


@asynccontextmanager
async def artifact_get(session: aiohttp.ClientSession, url: str) -> AsyncIterator[aiohttp.ClientResponse]:
    """GET an artifact. Only HTTPS on the artifacts host, and redirects are never followed,
    so a response can not send the fetch to another host or to plaintext HTTP."""
    if not is_artifact_url(url):
        raise aiohttp.InvalidURL(url)
    async with aiohttp_get_with_retries(session, url, allow_redirects=False) as response:
        yield response


class _XmlValidator:
    """Parser target that keeps nothing, only checks the document is well-formed JUnit-like XML."""

    def __init__(self) -> None:
        self.root: str | None = None

    def start(self, tag, attrib):
        if self.root is None:
            self.root = tag

    def end(self, tag):
        pass

    def data(self, data):
        pass

    def close(self):
        if self.root not in _ROOT_TAGS:
            raise ET.ParseError(f"unexpected root element {self.root!r}")
        return self.root


def results_urls(artifact_url: str) -> list[str] | None:
    """URLs of the JUnit results file for a Testing Farm artifact URL, most preferred first.

    Returns None for URLs outside the Testing Farm artifacts host, which are never fetched."""
    base_url = artifact_url.rstrip("/")
    parsed = urlparse(base_url)
    if parsed.netloc != TESTING_FARM_ARTIFACTS_HOST or parsed.scheme not in ("http", "https"):
        return None
    # Old links use plaintext HTTP, which the service also serves over HTTPS
    base_url = parsed._replace(scheme="https").geturl()
    if base_url.endswith((".xml", ".yaml", ".html")):
        return [base_url]
    return [f"{base_url}/results-junit.xml", f"{base_url}/results.xml"]


class ResultsFileCache:
    """Full results files of one agent run, kept on disk until the run ends."""

    def __init__(
        self,
        directory: Path,
        max_file_bytes: int = RESULTS_FILE_MAX_BYTES,
        max_total_bytes: int = RESULTS_CACHE_MAX_BYTES,
    ) -> None:
        self._directory = directory
        self._max_file_bytes = max_file_bytes
        self._max_total_bytes = max_total_bytes
        self._locks: dict[str, asyncio.Lock] = {}

    def _used_bytes(self) -> int:
        return sum(f.stat().st_size for f in self._directory.iterdir() if f.is_file())

    async def file_for(self, session: aiohttp.ClientSession, artifact_url: str) -> Path | None:
        """Path of the cached results file, downloading it on first use. None if no URL has a usable one.

        A candidate that is not well-formed results XML, or is over a byte limit, is discarded and the
        next candidate is tried."""
        return await self._first_usable(session, results_urls(artifact_url) or [])

    async def results_xml_for(self, session: aiohttp.ClientSession, artifact_url: str) -> Path | None:
        """Path of the full results.xml, which holds the artifact links. Unlike file_for, this never falls
        back to results-junit.xml, which omits those links."""
        candidates = [url for url in results_urls(artifact_url) or [] if url.endswith("/results.xml")]
        return await self._first_usable(session, candidates)

    async def _first_usable(self, session: aiohttp.ClientSession, urls: list[str]) -> Path | None:
        for url in urls:
            path = self._directory / f"{hashlib.sha256(url.encode()).hexdigest()[:24]}.xml"
            # The agent can run a search and a fetch of the same plan at once. The lock makes the second
            # caller wait for the first download, instead of writing the same partial file at the same time.
            async with self._locks.setdefault(path.name, asyncio.Lock()):
                if path.exists():
                    return path
                if await self._download(session, url, path):
                    return path
        return None

    async def _download(self, session: aiohttp.ClientSession, url: str, path: Path) -> bool:
        partial = path.with_suffix(".part")
        try:
            async with artifact_get(session, url) as response:
                if response.status != 200:
                    logger.warning("Got HTTP %d for %s", response.status, url)
                    return False
                limit = min(self._max_file_bytes, self._max_total_bytes - self._used_bytes())
                if (response.content_length or 0) > limit:
                    raise DownloadTooLargeError(f"announced {response.content_length} bytes")
                parser = ET.XMLParser(target=_XmlValidator())  # noqa: S314 -- Testing Farm artifacts
                size = 0
                with partial.open("wb") as file:
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        size += len(chunk)
                        if size > limit:
                            raise DownloadTooLargeError(f"more than {limit} bytes")
                        parser.feed(chunk)
                        file.write(chunk)
                parser.close()
            partial.replace(path)
            return True
        except DownloadTooLargeError as e:
            logger.warning("Not caching %s, over the size limit: %s", url, e)
        except ET.ParseError as e:
            logger.warning("Not caching %s, not a results file: %s", url, e)
        except (aiohttp.ClientError, TimeoutError) as e:
            logger.warning("Error fetching %s: %s", url, e)
        finally:
            # Also reached on cancellation, so no partial file outlives its download
            partial.unlink(missing_ok=True)
        return False


def search_results_file(path: Path, needle: str, max_testcases: int) -> dict[str, Any]:
    """Testcases whose name, output or failure text contains needle (case-insensitive).

    Streams the file, so it never holds more than one testcase in memory. Returns the number of
    matching testcases and the first max_testcases of them, each with a few matching lines."""
    lowered = needle.lower()
    matching = 0
    testcases: list[dict[str, Any]] = []
    suite_name = ""
    for event, element in ET.iterparse(path, events=("start", "end")):  # noqa: S314 -- Testing Farm artifacts
        if element.tag == "testsuite" and event == "start":
            suite_name = element.get("name") or ""
        elif element.tag == "testcase" and event == "end":
            excerpts = _excerpts(element, lowered)
            name = element.get("name") or "unknown"
            if lowered in name.lower() or excerpts:
                matching += 1
                if len(testcases) < max_testcases:
                    testcases.append(
                        {
                            "suite": suite_name,
                            **({"classname": element.get("classname")} if element.get("classname") else {}),
                            "name": name,
                            "status": testcase_status(element)[0],
                            "matches": excerpts[:SEARCH_EXCERPTS_PER_TESTCASE],
                        }
                    )
            element.clear()
    return {"matching_testcases": matching, "testcases": testcases}


def _excerpts(case: ET.Element, lowered_needle: str) -> list[str]:
    """Lines of the testcase's text (output, failure text, messages) that contain the needle."""
    found = []
    for child in case.iter():
        if child is case:
            continue
        lines = [
            line for piece in (child.text or "", child.get("message") or "") for line in piece.splitlines()
        ]
        found.extend(
            f"{child.tag}: {line.strip()[:SEARCH_EXCERPT_CHARS]}"
            for line in lines
            if lowered_needle in line.lower()
        )
    return found


class SearchTestingFarmResultsInput(BaseModel):
    artifact_url: str = Field(
        description="Testing Farm artifact URL of a plan, as given in the MR results (e.g. plan_urls)."
    )
    needle: str = Field(
        description=(
            "Text to find, matched case-insensitively in testcase names, output and failure messages. "
            "Use a CVE id such as CVE-2025-12345, or a package or feature name."
        )
    )
    max_testcases: int = Field(
        default=20, ge=1, le=100, description="How many matching testcases to return in full detail."
    )


class SearchTestingFarmResultsTool(Tool[SearchTestingFarmResultsInput, ToolRunOptions, JSONToolOutput[dict]]):
    """Searches the full results file of a Testing Farm plan, including its test output."""

    name = "search_testing_farm_results"  # type: ignore
    timeout = RESULTS_FILE_TOOL_TIMEOUT_SECONDS
    description = (  # type: ignore
        "Search the full results file of a Testing Farm plan for a text, such as a CVE id. Looks at testcase "
        "names, test output and failure messages, so it finds coverage in tests whose names do not mention "
        "the CVE (for example upstream test suites). Returns the matching testcases with a few matching "
        "lines each. Use it to check whether a CVE is tested in a plan."
    )
    input_schema = SearchTestingFarmResultsInput  # type: ignore

    def __init__(
        self, options: dict[str, Any] | None = None, results_cache: ResultsFileCache | None = None
    ) -> None:
        super().__init__(options=options)
        # Without a cache (the gateway's instance) each request downloads into a scratch directory of its
        # own, removed when the request ends, so nothing accumulates between requests
        self._results_cache = results_cache

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(namespace=["tool", "testing_farm", self.name], creator=self)

    async def _run(
        self,
        input: SearchTestingFarmResultsInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[dict]:
        if results_urls(input.artifact_url) is None:
            raise ToolError(f"Invalid artifact URL: {input.artifact_url}")
        try:
            with tempfile.TemporaryDirectory(prefix="testing-farm-results-") as scratch:
                cache = self._results_cache or ResultsFileCache(Path(scratch))
                async with aiohttp.ClientSession(timeout=RESULTS_FILE_TIMEOUT) as session:
                    path = await cache.file_for(session, input.artifact_url)
                if path is None:
                    raise ToolError(f"Could not fetch test results from {input.artifact_url}")
                found = search_results_file(path, input.needle, input.max_testcases)
        except ToolError:
            raise
        except ET.ParseError as e:
            raise ToolError(f"Results file of {input.artifact_url} is not valid JUnit XML: {e}") from e
        except Exception as e:
            # Log the traceback and name the exception, so the model sees more than "Tool Error"
            logger.exception("Searching %s for %r failed", input.artifact_url, input.needle)
            raise ToolError(f"Search of {input.artifact_url} failed: {type(e).__name__}: {e}") from e
        return JSONToolOutput(result={"needle": input.needle, **found})
