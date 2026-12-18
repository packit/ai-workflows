#!/usr/bin/env python3
"""
Parse and summarize the Ymir `error_list` (or any Valkey list).

Intended to be fed by the `make show-error-list` target, which pipes
`oc exec deployment/valkey -- valkey-cli --no-raw LRANGE error_list 0 -1` into
it. It can also fetch the list itself, or read a saved dump.

The list is awkward to read with `jq` because:
  * valkey-cli/redis-cli framing (`1) "<C-escaped value>"` with `--no-raw` or a
    TTY, or raw newline-separated values when piped) wraps each element, and
  * error payloads are double-JSON-encoded, with the real tool error buried in a
    `details` traceback or a `{"type":"text","text":"Error executing tool ..."}`
    object.

This script strips the framing, decodes the payloads, extracts the issue key and
the tool error, and prints a per-issue summary plus a per-tool-error breakdown
(the list is cumulative across runs, so the breakdown is the useful signal).

Usage:
    make show-error-list                               # from openshift/ (preferred)
    python3 scripts/error_list.py                       # fetch via oc directly
    python3 scripts/error_list.py --queue rebase_queue_c9s  # any list
    python3 scripts/error_list.py --json                # machine-readable
    oc exec deployment/valkey -- valkey-cli --no-raw LRANGE error_list 0 -1 \
        | python3 scripts/error_list.py --file -
    python3 scripts/error_list.py --file dump.txt       # parse a saved dump
    python3 scripts/error_list.py --include-closed      # keep entries of closed issues

By default, entries whose Jira issue is no longer open (status category
"Done") are hidden. Statuses are looked up through the MCP gateway deployment,
so Jira credentials stay in the cluster. The same lookup also fetches each
issue's RHEL component (the Jira `components` field), which is shown next to
the issue key. If the lookup fails, a warning is printed and nothing is
hidden and no components are shown. Pass `--include-closed` to skip the
lookup.

Structure: `ErrorEntry` parses one list element, `JiraEnricher` attaches live
Jira state (status category, RHEL component) and filters closed issues with
fail-open semantics, and `ErrorListReport` renders the table or JSON output.

Read-only: it never mutates the queue.
"""

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ISSUE_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")
RC_LINE = re.compile(r'^\s*\d+\)\s+"(.*)"\s*$')  # valkey-cli interactive line


@dataclass
class ErrorEntry:
    """One parsed element of the error_list dump.

    Knows where an issue key and a human-readable reason hide in the various
    payload shapes (triage tasks, agent tasks, ErrorListEntry wrappers, legacy
    bare ErrorData objects, and unparsable raw text) — all of that parsing
    knowledge lives in the static helpers below.
    """

    _ISSUE_RE = re.compile(r"RHEL-\d+")
    _TOOL_ERR_RE = re.compile(r"Error executing tool ([\w.]+): (.+?)(?:\\n|\n|\"|$)")
    _AGENT_ERR_RE = re.compile(r"(AgentError: [^\"\\\n]+)")
    _REASON_FIELDS = ("details", "error", "message", "status", "traceback", "reason", "text")

    issue: str
    reason: str
    parsed: bool
    error_id: int | None = None
    timestamp: str | None = None
    requeueable: bool = False
    # RHEL components from the Jira lookup; None when the lookup was skipped
    # or failed, [] when Jira knows the issue but it has no components.
    components: list[str] | None = None

    @classmethod
    def from_element(cls, raw: str) -> "ErrorEntry":
        obj = try_json(raw)
        return cls(
            issue=cls._issue_of(obj, raw),
            reason=cls._reason_of(obj, raw),
            parsed=obj is not None,
            **cls._meta_of(obj),
        )

    @property
    def signature(self) -> str:
        """Tool-error signature used for the per-error-type breakdown."""
        m = re.match(r"([\w.]+):", self.reason)
        return m.group(1) if m else self.reason[:40]

    @property
    def component_str(self) -> str:
        """Render the issue's components, or '-' when unknown (no lookup/failed)."""
        return ", ".join(self.components) if self.components else "-"

    def to_dict(self) -> dict:
        """JSON shape of the entry; omits components when they were never fetched."""
        out = {
            "issue": self.issue,
            "reason": self.reason,
            "parsed": self.parsed,
            "error_id": self.error_id,
            "timestamp": self.timestamp,
            "requeueable": self.requeueable,
        }
        if self.components is not None:
            out["components"] = self.components
        return out

    @staticmethod
    def _issue_str(val) -> str:
        """Coerce an issue value to a string key (Jira sometimes nests it as {"key": ...})."""
        if isinstance(val, dict) and "key" in val:
            return str(val["key"])
        return str(val)

    @classmethod
    def _issue_of(cls, obj, raw: str) -> str:
        if isinstance(obj, dict):
            meta = obj.get("metadata")
            if isinstance(meta, dict) and meta.get("issue"):
                return cls._issue_str(meta["issue"])
            for key in ("jira_issue", "issue", "issue_key"):
                if obj.get(key):
                    return cls._issue_str(obj[key])
            # ErrorListEntry wrapper: the real ErrorData is nested under "error".
            err = obj.get("error")
            if isinstance(err, dict):
                for key in ("jira_issue", "issue", "issue_key"):
                    if err.get(key):
                        return cls._issue_str(err[key])
        m = cls._ISSUE_RE.search(raw)
        return m.group(0) if m else "?"

    @classmethod
    def _reason_of(cls, obj, raw: str) -> str:
        m = cls._TOOL_ERR_RE.search(raw)
        if m:
            return f"{m.group(1)}: {m.group(2).strip()[:90]}"
        a = cls._AGENT_ERR_RE.search(raw)
        if a:
            return a.group(1)[:100]
        if isinstance(obj, dict):
            # ErrorListEntry wrapper: look at the top level, then the nested ErrorData.
            candidates = [obj]
            if isinstance(obj.get("error"), dict):
                candidates.append(obj["error"])
            for candidate in candidates:
                for f in cls._REASON_FIELDS:
                    v = candidate.get(f)
                    if isinstance(v, dict):
                        continue  # the wrapper's own "error" key — handled via `candidates`
                    if v:
                        lines = str(v).splitlines()
                        first = lines[0] if lines else ""
                        if first.strip():
                            return first[:100]
            if "attempts" in obj or "metadata" in obj:
                return f"(Task, attempts={obj.get('attempts', '?')}, no error field)"
        line = next((ln for ln in raw.splitlines() if ln.strip()), "")
        return line[:100] or "(empty)"

    @staticmethod
    def _meta_of(obj) -> dict:
        """Extract error_id/timestamp/requeueable from an ErrorListEntry wrapper.

        Older entries pushed before ErrorListEntry existed are bare ErrorData
        objects with no "error_id" key — treated as legacy/non-requeueable.
        """
        if isinstance(obj, dict) and "error_id" in obj:
            return {
                "error_id": obj.get("error_id"),
                "timestamp": obj.get("timestamp"),
                "requeueable": bool(obj.get("queue") and obj.get("task")),
            }
        return {"error_id": None, "timestamp": None, "requeueable": False}


class JiraEnricher:
    """Attach live Jira state to entries and filter closed issues.

    Looks up each issue's status category and RHEL components through the MCP
    gateway deployment (so Jira credentials stay in the cluster). Fail-open:
    when the lookup fails, :meth:`enrich` returns None and the caller shows
    every entry without components. Moved issues (key changed) are treated
    as unknown on purpose — see jira_issue_info.py.
    """

    # The gateway-side lookup lives in jira_issue_info.py, piped to
    # `oc exec ... -- python3 -` so Jira credentials stay in the cluster AND
    # the executed code always comes from the local checkout (no deployment
    # skew against the gateway image).
    _SCRIPT_PATH = Path(__file__).resolve().with_name("jira_issue_info.py")
    # oc exec outer timeout for the gateway-side lookup.
    _OUTER_TIMEOUT_S = 120

    def __init__(self, deployment: str = "mcp-gateway"):
        self._deployment = deployment

    def fetch(self, keys: list[str]) -> dict[str, dict] | None:
        """Return {issue_key: {status, components}} via the gateway, or None on failure."""
        if not keys:
            return {}
        cmd = ["oc", "exec", "-i", f"deployment/{self._deployment}", "--", "python3", "-", json.dumps(keys)]
        try:
            proc = subprocess.run(  # noqa: S603
                cmd,
                input=self._SCRIPT_PATH.read_bytes(),
                capture_output=True,
                timeout=self._OUTER_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            print(f"warning: could not query Jira issue info ({e}); showing all entries.", file=sys.stderr)
            return None
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
            print(
                f"warning: Jira info lookup via {self._deployment} failed "
                f"(exit {proc.returncode}): {stderr}; showing all entries.",
                file=sys.stderr,
            )
            return None
        try:
            result = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            print("warning: unexpected Jira info lookup output; showing all entries.", file=sys.stderr)
            return None
        return result if isinstance(result, dict) else None

    def enrich(self, entries: list[ErrorEntry]) -> tuple[list[ErrorEntry], list[ErrorEntry]] | None:
        """Filter closed entries and attach components to the kept ones.

        Returns (kept, closed); issues with unknown status are kept. Returns
        None when the Jira lookup failed, so the caller can show everything.
        """
        keys = sorted({e.issue for e in entries if ISSUE_KEY_RE.fullmatch(e.issue)})
        info = self.fetch(keys)
        if info is None:
            return None
        kept: list[ErrorEntry] = []
        closed: list[ErrorEntry] = []
        for entry in entries:
            issue_info = info.get(entry.issue) or {}
            if issue_info.get("status") == "done":
                closed.append(entry)
            else:
                entry.components = issue_info.get("components")
                kept.append(entry)
        return kept, closed


class ErrorListReport:
    """Aggregated view over the kept entries (plus the hidden closed ones)."""

    def __init__(self, queue: str, entries: list[ErrorEntry], closed: list[ErrorEntry]):
        self.queue = queue
        self.entries = entries
        self.closed = closed

    @property
    def total(self) -> int:
        return len(self.entries)

    @property
    def parsed_count(self) -> int:
        return sum(1 for e in self.entries if e.parsed)

    @property
    def requeueable_count(self) -> int:
        return sum(1 for e in self.entries if e.requeueable)

    def by_issue(self) -> dict[str, Counter]:
        grouped: dict[str, Counter] = {}
        for e in self.entries:
            grouped.setdefault(e.issue, Counter())[e.reason] += 1
        return grouped

    def by_signature(self) -> Counter:
        return Counter(e.signature for e in self.entries)

    def render_json(self) -> None:
        print(
            json.dumps(
                {
                    "queue": self.queue,
                    "total": self.total,
                    "parsed": self.parsed_count,
                    "hidden_closed": len(self.closed),
                    "by_issue": dict(Counter(e.issue for e in self.entries).most_common()),
                    "by_error": dict(self.by_signature().most_common()),
                    "entries": [e.to_dict() for e in self.entries],
                },
                indent=2,
            )
        )

    def render_table(self) -> None:
        hidden = (
            f", {len(self.closed)} hidden for closed issues — use --include-closed to show"
            if self.closed
            else ""
        )
        print(
            f"\n{self.queue}: {self.total} entr{'y' if self.total == 1 else 'ies'} "
            f"({self.parsed_count} parsed{hidden})\n"
        )
        grouped = self.by_issue()
        # One pass over the entries: entries sharing an issue share its components.
        components = {e.issue: e.component_str for e in self.entries}
        width = max((len(k) for k in grouped), default=4)
        print("By issue:")
        for issue, reasons in sorted(grouped.items(), key=lambda kv: -sum(kv[1].values())):
            n = sum(reasons.values())
            tag = f" (x{n})" if n > 1 else ""
            component = components.get(issue, "-")
            print(f"  {issue:<{width}}{tag}  [{component}]  {reasons.most_common(1)[0][0][:90]}")
        print("\nBy error type:")
        for sig, n in self.by_signature().most_common():
            print(f"  {n:>3}x  {sig}")

        if self.total:
            print(
                f"\n{self.requeueable_count}/{self.total} entries are requeueable "
                "(have error_id + queue + task)."
            )
            print("\nEntries (use `make requeue-error ERROR_ID=<id>` on [requeueable] rows):")
            for e in self.entries:
                if e.error_id is None:
                    id_str, status = "id=-", "legacy"
                elif e.requeueable:
                    id_str, status = f"id={e.error_id}", "requeueable"
                else:
                    id_str, status = f"id={e.error_id}", "non-requeueable"
                ts = e.timestamp or "-"
                print(
                    f"  [{id_str:<10}] [{status:<15}] {ts}  {e.issue:<{width}}  [{e.component_str}]  "
                    f"{e.reason[:80]}"
                )


def fetch_via_oc(queue: str, deployment: str) -> str:
    # --no-raw forces the `N) "<C-escaped>"` framing: each element on one
    # physical line with newlines escaped, which to_elements parses unambiguously
    # (raw output can't be split reliably when an element spans multiple lines).
    cmd = [
        "oc",
        "exec",
        f"deployment/{deployment}",
        "--",
        "valkey-cli",
        "--tls",
        "--cert",
        "/tls/tls.crt",
        "--key",
        "/tls/tls.key",
        "--cacert",
        "/etc/pki/service-ca/service-ca.crt",
        "--no-raw",
        "LRANGE",
        queue,
        "0",
        "-1",
    ]
    print(f"Running: {' '.join(cmd)}", file=sys.stderr)
    try:
        # Capture bytes and decode as UTF-8 explicitly: text=True would use the
        # locale encoding (US-ASCII under a C/POSIX locale, common in containers)
        # and crash on non-ASCII output. Matches how the --file paths decode.
        proc = subprocess.run(cmd, capture_output=True, timeout=60)  # noqa: S603
    except OSError as e:
        sys.exit(f"error: failed to run `oc` ({e}). Pipe a dump in via `--file -` instead.")
    except subprocess.TimeoutExpired:
        sys.exit("error: `oc exec` timed out. Check cluster connectivity / VPN.")
    stdout = proc.stdout.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace")
        sys.exit(
            f"error: oc exec failed (exit {proc.returncode}). "
            f"Are you logged in (`oc whoami`) and is the `{deployment}` deployment present?\n"
            f"{stderr.strip()[:300]}"
        )
    return stdout


def _unescape_rediscli(s: str) -> str:
    """Undo valkey-cli/redis-cli C-style escaping of a quoted bulk string.

    redis-cli emits each non-ASCII byte as its own ``\\xNN`` escape, so a
    multibyte UTF-8 character arrives as several escapes. Rebuild a byte buffer
    and decode it as UTF-8 at the end to recover such characters intact rather
    than turning each byte into a separate code point.
    """
    out, i, n = bytearray(), 0, len(s)
    # Mirror redis-cli's sdscatrepr escapes: \n \r \t \a \b \v \f plus " and \.
    simple = {
        "n": b"\n",
        "t": b"\t",
        "r": b"\r",
        "a": b"\a",
        "b": b"\b",
        "v": b"\v",
        "f": b"\f",
        '"': b'"',
        "\\": b"\\",
    }
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "x" and i + 3 < n:
                try:
                    out.append(int(s[i + 2 : i + 4], 16))
                    i += 4
                    continue
                except ValueError:
                    pass
            out.extend(simple.get(nxt, nxt.encode("utf-8", "replace")))
            i += 2
        else:
            out.extend(c.encode("utf-8", "replace"))
            i += 1
    return out.decode("utf-8", errors="replace")


def try_json(s: str):
    """Decode a possibly double-JSON-encoded element into a dict, or None.

    Shared with requeue_error.py, which decodes the same elements to find
    and re-push the stored task payload.
    """
    v = s
    for _ in range(3):
        try:
            v = json.loads(v)
        except (json.JSONDecodeError, TypeError):
            return None
        if isinstance(v, dict):
            return v
        if not isinstance(v, str):
            return None
    return None


def to_elements(blob: str) -> list[str]:
    """Split the LRANGE dump into raw element strings.

    Prefers the `N) "..."` framing (from `--no-raw`, or an interactive TTY),
    which puts each element on one physical line and is unambiguous. Falls back
    to a best-effort scan for raw/piped output: concatenated JSON objects are
    decoded individually, and any other text is taken one line per element
    (valkey-cli `--raw` separates elements with newlines). A raw element that
    itself spans multiple lines cannot be reassembled here — prefer `--no-raw`.
    """
    lines = blob.splitlines()
    # --no-raw always prefixes the first element with `1) "..."`, so detect the
    # framing from the first non-empty line only. Probing every line with any()
    # would misfire on a raw traceback line that happens to look like `N) "..."`.
    first_line = next((ln for ln in lines if ln.strip()), None)
    if first_line and RC_LINE.match(first_line):
        return [_unescape_rediscli(m.group(1)) for line in lines if (m := RC_LINE.match(line))]
    elems, dec, i, n = [], json.JSONDecoder(), 0, len(blob)
    while i < n:
        while i < n and blob[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        if blob[i] == "{":
            try:
                obj, end = dec.raw_decode(blob, i)
                elems.append(json.dumps(obj))
                i = end
                continue
            except json.JSONDecodeError:
                pass
        nl = blob.find("\n", i)
        end = n if nl == -1 else nl
        chunk = blob[i:end].strip()
        if chunk:
            elems.append(chunk)
        i = end
    return elems


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--queue", default="error_list", help="Valkey list name (default: error_list)")
    ap.add_argument(
        "--deployment", default="valkey", help="OpenShift deployment running valkey (default: valkey)"
    )
    ap.add_argument("--file", help="Parse a saved `LRANGE ... 0 -1` dump; use '-' to read stdin")
    ap.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    ap.add_argument(
        "--include-closed",
        action="store_true",
        help="Also show entries whose Jira issue is closed (skips the Jira status lookup)",
    )
    ap.add_argument(
        "--jira-deployment",
        default="mcp-gateway",
        help="Deployment with Jira credentials used to look up issue statuses (default: mcp-gateway)",
    )
    args = ap.parse_args()

    if args.file == "-":
        # Decode as UTF-8 regardless of locale: dumps carry non-ASCII tracebacks
        # and the default stdin encoding is the C locale (ASCII) in cron/CI pods.
        blob = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    elif args.file:
        try:
            with open(args.file, encoding="utf-8", errors="replace") as fh:
                blob = fh.read()
        except OSError as e:
            sys.exit(f"error: failed to read file '{args.file}': {e}")
    else:
        blob = fetch_via_oc(args.queue, args.deployment)

    entries = [ErrorEntry.from_element(elem) for elem in to_elements(blob)]
    closed: list[ErrorEntry] = []
    if not args.include_closed:
        result = JiraEnricher(args.jira_deployment).enrich(entries)
        if result is not None:
            entries, closed = result

    report = ErrorListReport(args.queue, entries, closed)
    if args.json:
        report.render_json()
    else:
        report.render_table()


if __name__ == "__main__":
    main()
