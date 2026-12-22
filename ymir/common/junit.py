"""JUnit results.xml parsing shared by the Testing Farm tools and the MR testing agent.

The files can be many megabytes (system-out of every testcase), so they are parsed as they
arrive and only the fields the callers use are kept."""

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

_RESULT_STATUS = {
    "passed": "passed",
    "pass": "passed",
    "failed": "failed",
    "fail": "failed",
    "error": "error",
    "skipped": "skipped",
    "skip": "skipped",
}
_CHILD_STATUS = {"failure": "failed", "error": "error", "skipped": "skipped"}


@dataclass
class JunitTestcase:
    name: str
    status: str
    message: str
    # (log name, log URL) for every <log> of the testcase, e.g. ("data/result.json", "https://...")
    logs: list[tuple[str, str]] = field(default_factory=list)
    classname: str = ""

    @property
    def log_urls(self) -> list[str]:
        return [href for _, href in self.logs]


@dataclass
class JunitSuite:
    name: str
    testcases: list[JunitTestcase] = field(default_factory=list)
    # Per status, over every testcase of the suite, including those not retained in testcases
    counts: dict[str, int] = field(default_factory=dict)


class JunitStreamParser:
    """Feed a results file chunk by chunk, then call close() for its suites.

    Each testcase element is cleared once read, so memory is bounded by the largest testcase
    rather than the whole file. Raises xml.etree.ElementTree.ParseError on invalid XML.

    By default every testcase is retained in full. To bound what is retained, pass statuses (keep only
    testcases of these statuses), offset and limit (keep that window of the kept testcases, in file
    order) and max_message_chars (cut longer messages). Per-suite counts always cover every testcase,
    and ``matching`` is the number of testcases that passed the statuses filter."""

    def __init__(
        self,
        statuses: frozenset[str] | None = None,
        offset: int = 0,
        limit: int | None = None,
        max_message_chars: int | None = None,
    ) -> None:
        self._statuses = statuses
        self._offset = offset
        self._limit = limit
        self._max_message_chars = max_message_chars
        self.matching = 0
        self._parser = ET.XMLPullParser(events=("start", "end"))
        self._suites: list[JunitSuite] = []
        self._current: JunitSuite | None = None

    def feed(self, chunk: bytes | str) -> None:
        self._parser.feed(chunk)
        self._handle_events()

    def close(self) -> list[JunitSuite]:
        self._parser.close()
        self._handle_events()
        return self._suites

    def _handle_events(self) -> None:
        for event, element in self._parser.read_events():
            if element.tag == "testsuite" and event == "start":
                self._current = JunitSuite(element.get("name") or "")
                self._suites.append(self._current)
            elif element.tag == "testcase" and event == "end":
                if self._current is None:
                    self._current = JunitSuite("")
                    self._suites.append(self._current)
                status, message = testcase_status(element)
                counts = self._current.counts
                counts[status] = counts.get(status, 0) + 1
                if self._statuses is None or status in self._statuses:
                    index = self.matching
                    self.matching += 1
                    if index >= self._offset and (self._limit is None or index < self._offset + self._limit):
                        if self._max_message_chars is not None:
                            message = message[: self._max_message_chars]
                        logs = [
                            (log.get("name") or "", href)
                            for log in element.iter("log")
                            if (href := log.get("href"))
                        ]
                        self._current.testcases.append(
                            JunitTestcase(
                                element.get("name") or "unknown",
                                status,
                                message,
                                logs,
                                element.get("classname") or "",
                            )
                        )
                element.clear()


def parse_junit_file(path: Path) -> list[JunitSuite]:
    """Parse a results file on disk, reading it in chunks. Raises ParseError on invalid XML."""
    parser = JunitStreamParser()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(64 * 1024), b""):
            parser.feed(chunk)
    return parser.close()


def parse_junit_text(content: str) -> list[JunitSuite]:
    """Parse a complete results file already held in memory. Raises ParseError on invalid XML."""
    parser = JunitStreamParser()
    parser.feed(content)
    return parser.close()


def testcase_status(case: ET.Element) -> tuple[str, str]:
    """Return a testcase's status and, for a failure, error, or skip, its message.

    Testing Farm's JUnit files (results-junit.xml) mark outcomes with a child element and
    carry no ``result`` attribute, while results.xml carries ``result`` on each testcase.
    Child elements win, so both formats resolve the same way."""
    for tag in ("failure", "error", "skipped"):
        if (element := case.find(tag)) is not None:
            return _CHILD_STATUS[tag], (element.get("message") or element.text or "").strip()
    return _RESULT_STATUS.get(case.get("result") or "", "passed"), ""
