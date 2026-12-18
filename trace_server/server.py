#!/usr/bin/env python3
"""Trace server: receives OTLP spans, stores in SQLite, serves filtered queries.

Receives spans from the OTel Collector via OTLP HTTP and stores them in a
SQLite database. Spans are indexed by Jira issue key and agent type for
efficient querying.

Agent types are auto-detected from span names ending in ``Agent`` or
``Analyst`` (e.g. ``BackportAgent`` -> ``backport``).  No configuration
is needed when new agent types are added.

Jira issues may be comma-delimited or array-valued in the ``jira.issue``
span attribute.  Issues are propagated across all spans in a trace so
that the entire trace is discoverable from any associated issue.

Endpoints
---------
POST /v1/traces
    OTLP HTTP receiver. Accepts both protobuf (application/x-protobuf)
    and JSON (application/json) trace data.

GET /traces/
    List all Jira issues that have recorded spans.

GET /traces/recent
    Return recent root workflow spans without iterating over all issues.

    since       Time window in seconds (default: 10800 = 3 h).
    workflow    Filter to a specific workflow name (e.g. BackportWorkflow).
    limit       Max traces to return (default: 100).

    Example: curl 'https://trace-server.example.com/traces/recent?since=86400'

GET /traces/<issue>
    Query spans for a specific Jira issue. Supports filtering via query
    parameters (all are optional and combinable):

    agent_type  Filter by agent type (auto-detected from span names).
                Only selects which traces qualify; does not narrow the
                spans returned from those traces.
    trace_id    Return only spans belonging to a specific trace.
    name        Comma-separated span names (e.g. TriageAgent,think,
                final_answer). Both selects which traces qualify (a trace
                needs at least one matching span) AND narrows the
                returned spans to just those names.
    last        Return only the N most recent traces (by earliest span
                start time).
    since       Only return spans with start_time >= this value
                (nanosecond timestamp). Useful for incremental polling.
    error_only  If truthy (e.g. "1", "true"), only return spans with
                status_code == 2 (ERROR).

    The browser uses view=grouped to display triage spans by Temporal run.

    Examples:
        curl https://trace-server.example.com/traces/RHEL-12345
        curl 'https://trace-server.example.com/traces/RHEL-12345?agent_type=triage&last=1'
        curl 'https://trace-server.example.com/traces/RHEL-12345?name=think,final_answer&last=3'
        curl 'https://trace-server.example.com/traces/RHEL-12345?error_only=1'
        curl 'https://trace-server.example.com/traces/RHEL-12345?trace_id=abcd&name=build_package'

Environment variables
---------------------
TRACE_DB_PATH       Path to the SQLite database file (default: /data/traces.db).
TRACE_SERVER_PORT   Port to listen on (default: 8080).
TRACE_LOG_LEVEL     Log level: DEBUG, INFO, WARNING, ERROR (default: INFO).
"""

import base64
import contextlib
import gzip
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from google.protobuf.json_format import MessageToDict
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

logger = logging.getLogger(__name__)

DB_PATH = os.environ.get("TRACE_DB_PATH", "/data/traces.db")
PORT = int(os.environ.get("TRACE_SERVER_PORT", "8080"))
LOG_LEVEL = os.environ.get("TRACE_LOG_LEVEL", "INFO").upper()
MAX_PAYLOAD_SIZE = 100 * 1024 * 1024  # 100 MB
MAX_LAST_TRACES = 900
QUERY_TIMEOUT_SECONDS = 5.0
QUERY_BUSY_RETRY_SECONDS = 0.05
RETENTION_DAYS = max(1, int(os.environ.get("TRACE_RETENTION_DAYS", "14")))
TLS_CERT_FILE = os.environ.get("TLS_CERT_FILE", "")
TLS_KEY_FILE = os.environ.get("TLS_KEY_FILE", "")

OIDC_AUTHORITY = os.environ.get("OIDC_AUTHORITY", "")
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "")
OIDC_API_URL = os.environ.get("OIDC_API_URL", "")
OIDC_SCOPE = os.environ.get("OIDC_SCOPE", "openid id.username")
STATIC_DIR = Path(__file__).resolve().parent / "static"
_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}
_STATUS_CODE_NAMES = {"STATUS_CODE_UNSET": 0, "STATUS_CODE_OK": 1, "STATUS_CODE_ERROR": 2}
_SQL_VAR_LIMIT = 500
_TEMPORAL_TRIAGE_ID_RE = re.compile(r"triage/([A-Z][A-Z0-9_]*-[0-9]+)(?:/analysis/[^/]+)?")
_TRIAGE_INDEX_VERSION = 1

_local = threading.local()


def _is_sqlite_busy(error: Exception) -> bool:
    # SQLite may report an extended busy code, such as SQLITE_BUSY_RECOVERY.
    return (getattr(error, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_BUSY


def get_db() -> sqlite3.Connection:
    if not hasattr(_local, "db"):
        deadline = getattr(_local, "query_deadline", None)
        if deadline is None:
            _local.db = sqlite3.connect(DB_PATH, timeout=30.0)
            _local.db.execute("PRAGMA journal_mode=TRUNCATE")
        else:
            _local.db = sqlite3.connect(f"{Path(DB_PATH).resolve().as_uri()}?mode=ro", uri=True, timeout=0)
            _local.db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        _local.db.row_factory = sqlite3.Row
    return _local.db


def configure_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, LOG_LEVEL, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )


def _temporal_triage_issue(workflow_id: object) -> str | None:
    if isinstance(workflow_id, str) and (match := _TEMPORAL_TRIAGE_ID_RE.fullmatch(workflow_id)):
        return match.group(1)
    return None


def _triage_trace_id(workflow_id: str, run_id: str) -> str:
    return hashlib.sha256(json.dumps([workflow_id, run_id]).encode()).hexdigest()[:32]


def _register_triage_functions(db: sqlite3.Connection) -> None:
    db.create_function("temporal_triage_issue", 1, _temporal_triage_issue, deterministic=True)
    db.create_function("triage_trace_id", 2, _triage_trace_id, deterministic=True)


_BROWSER_SPANS_VIEW = """
    CREATE TEMP VIEW IF NOT EXISTS browser_trace_spans AS
        SELECT * FROM spans
        WHERE name != 'TriageIngressWorkflow' AND name NOT GLOB '*:TriageIngressWorkflow'
          AND COALESCE(json_extract(attributes, '$."ymir.triage.ingress_terminal".boolValue'), 0) != 1
"""


_INDEX_TRIAGE_SPANS = """
    WITH metadata AS (
        SELECT trace_id, span_id,
               json_extract(attributes, '$.temporalWorkflowID.stringValue') AS workflow_id,
               NULLIF(json_extract(attributes, '$.temporalRunID.stringValue'), '') AS run_id,
               NULLIF(json_extract(attributes, '$."ymir.triage.ingress_run_id".stringValue'), '')
                   AS ingress_run_id
        FROM spans WHERE workflow_name = 'TriageWorkflow'
    )
    INSERT OR REPLACE INTO trace_triage_refs (trace_id, span_id, jira_issue, run_alias, ingress_alias)
    SELECT trace_id, span_id, temporal_triage_issue(workflow_id),
           CASE WHEN run_id IS NOT NULL THEN triage_trace_id(workflow_id, run_id) END,
           CASE WHEN ingress_run_id IS NOT NULL
                THEN triage_trace_id('triage/' || temporal_triage_issue(workflow_id), ingress_run_id) END
    FROM metadata WHERE temporal_triage_issue(workflow_id) IS NOT NULL
"""


def _init_grouped_trace_views(
    db: sqlite3.Connection, *, since: int | None = None, issue: str | None = None, trace_id: str | None = None
) -> None:
    """Resolve candidates through indexes before doing the more expensive run correlation."""
    _register_triage_functions(db)
    db.executescript("""
        DROP TABLE IF EXISTS temp.grouped_triage_sources;
        DROP TABLE IF EXISTS temp.scoped_triage_traces;
        DROP TABLE IF EXISTS temp.scoped_temporal_spans;
        DROP VIEW IF EXISTS temp.ungrouped_trace_spans;
        DROP VIEW IF EXISTS temp.ungrouped_span_issues;
        DROP TABLE IF EXISTS temp.requested_issue_traces;
    """)
    db.execute(_BROWSER_SPANS_VIEW)
    if issue is not None:
        db.execute(
            """CREATE TEMP TABLE requested_issue_traces AS
               SELECT DISTINCT trace_id FROM span_issues WHERE jira_issue = ?""",
            (issue,),
        )
        db.executescript("""
            CREATE TEMP VIEW ungrouped_trace_spans AS
                SELECT s.* FROM requested_issue_traces CROSS JOIN browser_trace_spans s USING (trace_id);
            CREATE TEMP VIEW ungrouped_span_issues AS
                SELECT si.* FROM requested_issue_traces CROSS JOIN span_issues si USING (trace_id);
        """)
    else:
        db.executescript("""
            CREATE TEMP VIEW ungrouped_trace_spans AS SELECT * FROM browser_trace_spans;
            CREATE TEMP VIEW ungrouped_span_issues AS SELECT * FROM span_issues;
        """)
    if since is not None:
        issue_query = """
            SELECT DISTINCT r.jira_issue
            FROM (SELECT DISTINCT trace_id FROM spans INDEXED BY idx_start_time WHERE start_time >= ?) recent
            CROSS JOIN trace_triage_refs r USING (trace_id)
        """
        args = (since,)
    elif issue is not None:
        issue_query = """
            SELECT ? AS jira_issue
            UNION
            SELECT DISTINCT r.jira_issue
            FROM requested_issue_traces
            CROSS JOIN trace_triage_refs r USING (trace_id)
        """
        args = (issue,)
    else:
        issue_query = """
            SELECT jira_issue FROM trace_triage_refs WHERE trace_id = ?
            UNION SELECT jira_issue FROM trace_triage_refs WHERE run_alias = ?
            UNION SELECT jira_issue FROM trace_triage_refs WHERE ingress_alias = ?
        """
        args = (trace_id, trace_id, trace_id)
    db.execute(
        f"""CREATE TEMP TABLE scoped_triage_traces AS
            SELECT DISTINCT r.trace_id FROM ({issue_query}) issues
            CROSS JOIN trace_triage_refs r USING (jira_issue)""",  # noqa: S608
        args,
    )
    db.executescript("""
        -- Copy only the needed metadata so the correlation itself doesn't hold a read lock on the PVC.
        CREATE TEMP TABLE scoped_temporal_spans AS
            SELECT s.trace_id AS raw_trace_id, s.span_id, s.parent_span_id, s.name,
                   json_extract(s.attributes, '$.temporalWorkflowID.stringValue') AS workflow_id,
                   NULLIF(json_extract(s.attributes, '$.temporalRunID.stringValue'), '') AS run_id,
                   NULLIF(json_extract(s.attributes, '$."ymir.triage.ingress_run_id".stringValue'), '')
                       AS ingress_run_id,
                   r.jira_issue AS issue
            FROM scoped_triage_traces CROSS JOIN trace_triage_refs r USING (trace_id)
            CROSS JOIN spans s ON s.trace_id = r.trace_id AND s.span_id = r.span_id;
        CREATE TEMP TABLE grouped_triage_sources AS
            WITH parent_candidates AS (
                -- An analysis activity records the parent even when the client did not start a trace.
                SELECT workflow_id, run_id, ingress_run_id
                FROM scoped_temporal_spans
                WHERE name = 'RunActivity:read_eligibility'
                  AND workflow_id != 'triage/' || issue AND ingress_run_id IS NOT NULL
                UNION ALL
                -- Older instrumented traces already record the same relationship as a span edge.
                SELECT child.workflow_id, child.run_id, parent.run_id
                FROM scoped_temporal_spans child JOIN scoped_temporal_spans parent
                  ON parent.raw_trace_id = child.raw_trace_id AND parent.span_id = child.parent_span_id
                WHERE child.name = 'RunWorkflow:TriageAnalysisWorkflow'
                  AND parent.name = 'StartChildWorkflow:TriageAnalysisWorkflow'
                  AND parent.workflow_id = 'triage/' || child.issue
                  AND child.workflow_id != parent.workflow_id
            ),
            analysis_parents AS (
                SELECT workflow_id, run_id, MIN(ingress_run_id) AS ingress_run_id
                FROM parent_candidates
                GROUP BY workflow_id, run_id HAVING COUNT(DISTINCT ingress_run_id) = 1
            ),
            correlated AS (
                SELECT raw_trace_id, issue, spans.workflow_id AS original_workflow_id,
                       spans.run_id AS original_run_id,
                       CASE WHEN parent.ingress_run_id IS NOT NULL THEN 'triage/' || issue
                            WHEN spans.run_id IS NOT NULL THEN spans.workflow_id END AS workflow_id,
                       COALESCE(parent.ingress_run_id, spans.run_id) AS run_id
                FROM scoped_temporal_spans spans LEFT JOIN analysis_parents parent USING (workflow_id, run_id)
            )
            SELECT raw_trace_id, triage_trace_id(MIN(workflow_id), MIN(run_id)) AS trace_id,
                   MIN(issue) AS jira_issue,
                   CASE WHEN COUNT(DISTINCT original_workflow_id) = 1
                              AND COUNT(DISTINCT original_run_id) = 1
                        THEN triage_trace_id(MIN(original_workflow_id), MIN(original_run_id))
                   END AS previous_trace_id
            FROM correlated
            GROUP BY raw_trace_id
            HAVING COUNT(DISTINCT issue) = 1
               AND COUNT(DISTINCT workflow_id) = 1 AND COUNT(DISTINCT run_id) = 1;
        CREATE UNIQUE INDEX temp.idx_grouped_raw_trace ON grouped_triage_sources(raw_trace_id);
        CREATE INDEX temp.idx_grouped_previous_trace ON grouped_triage_sources(previous_trace_id);
        DROP TABLE temp.scoped_temporal_spans;
        DROP TABLE temp.scoped_triage_traces;
        CREATE TEMP VIEW IF NOT EXISTS grouped_temporal_spans AS
            SELECT t.trace_id, s.span_id,
                   CASE WHEN EXISTS (
                       SELECT 1 FROM browser_trace_spans parent
                       WHERE parent.trace_id = s.trace_id AND parent.span_id = s.parent_span_id
                    ) THEN s.parent_span_id ELSE substr(t.trace_id, 17) END AS parent_span_id,
                    s.name, s.start_time, s.end_time, s.status_code, t.jira_issue, s.agent_type,
                    s.attributes, 'TriageWorkflow' AS workflow_name, s.workstream_name
            FROM grouped_triage_sources t CROSS JOIN browser_trace_spans s ON s.trace_id = t.raw_trace_id
            UNION ALL
            SELECT t.trace_id, substr(t.trace_id, 17), '', 'TriageWorkflow', MIN(s.start_time),
                   MAX(s.end_time), 0, t.jira_issue, NULL,
                   CASE WHEN EXISTS (
                       SELECT 1 FROM spans terminal
                       WHERE terminal.name = 'Terminal:TriageIngressWorkflow'
                         AND terminal.jira_issue = t.jira_issue
                         AND terminal.end_time IS NOT NULL
                         AND json_extract(
                             terminal.attributes, '$."ymir.triage.ingress_terminal".boolValue'
                         ) = 1
                         AND json_extract(
                             terminal.attributes, '$.temporalWorkflowID.stringValue'
                         ) = 'triage/' || t.jira_issue
                         AND triage_trace_id(
                             json_extract(terminal.attributes, '$.temporalWorkflowID.stringValue'),
                             json_extract(terminal.attributes, '$.temporalRunID.stringValue')
                         ) = t.trace_id
                   ) THEN '{"temporal.grouped":{"boolValue":true},"temporal.terminal":{"boolValue":true}}'
                     ELSE '{"temporal.grouped":{"boolValue":true}}' END, 'TriageWorkflow',
                   CASE WHEN COUNT(DISTINCT s.workstream_name) = 1 THEN MAX(s.workstream_name) END
            FROM grouped_triage_sources t CROSS JOIN browser_trace_spans s ON s.trace_id = t.raw_trace_id
            GROUP BY t.trace_id, t.jira_issue;
        CREATE TEMP VIEW IF NOT EXISTS grouped_trace_spans AS
            SELECT s.trace_id, s.span_id, s.parent_span_id, s.name, s.start_time, s.end_time,
                   s.status_code, s.jira_issue, s.agent_type, s.attributes, s.workflow_name,
                   s.workstream_name
            FROM ungrouped_trace_spans s WHERE NOT EXISTS (
                SELECT 1 FROM grouped_triage_sources t WHERE t.raw_trace_id = s.trace_id
            )
            UNION ALL SELECT * FROM grouped_temporal_spans;
        CREATE TEMP VIEW IF NOT EXISTS grouped_trace_issues AS
            SELECT si.trace_id, si.span_id, si.jira_issue
            FROM ungrouped_span_issues si CROSS JOIN browser_trace_spans s USING (trace_id, span_id)
            WHERE NOT EXISTS (
                SELECT 1 FROM grouped_triage_sources t WHERE t.raw_trace_id = si.trace_id
            )
            UNION ALL
            SELECT t.trace_id, s.span_id, t.jira_issue
            FROM grouped_triage_sources t CROSS JOIN browser_trace_spans s ON s.trace_id = t.raw_trace_id;
    """)


def _init_triage_index(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS trace_triage_refs (
            trace_id TEXT NOT NULL,
            span_id TEXT NOT NULL,
            jira_issue TEXT NOT NULL,
            run_alias TEXT,
            ingress_alias TEXT,
            PRIMARY KEY (trace_id, span_id)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_triage_refs_issue ON trace_triage_refs(jira_issue, trace_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_triage_refs_run ON trace_triage_refs(run_alias)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_triage_refs_ingress ON trace_triage_refs(ingress_alias)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS trace_triage_index_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            version INTEGER NOT NULL,
            dirty INTEGER NOT NULL
        )
    """)
    db.execute("INSERT OR IGNORE INTO trace_triage_index_state VALUES (1, 0, 1)")

    # Use only built-in SQL so the triggers still run after rolling back to an older writer.
    # SQLite may not fire DELETE triggers for REPLACE, so the INSERT trigger also checks the old reference.
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS mark_triage_index_on_insert AFTER INSERT ON spans
        WHEN NEW.workflow_name = 'TriageWorkflow' OR EXISTS (
            SELECT 1 FROM trace_triage_refs WHERE trace_id = NEW.trace_id AND span_id = NEW.span_id
        )
        BEGIN
            UPDATE trace_triage_index_state SET dirty = 1 WHERE id = 1 AND dirty = 0;
        END
    """)
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS mark_triage_index_on_update
        AFTER UPDATE OF trace_id, span_id, workflow_name, attributes ON spans
        WHEN NEW.workflow_name = 'TriageWorkflow' OR EXISTS (
            SELECT 1 FROM trace_triage_refs WHERE trace_id = OLD.trace_id AND span_id = OLD.span_id
        )
        BEGIN
            UPDATE trace_triage_index_state SET dirty = 1 WHERE id = 1 AND dirty = 0;
        END
    """)
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS mark_triage_index_on_delete AFTER DELETE ON spans
        WHEN EXISTS (
            SELECT 1 FROM trace_triage_refs WHERE trace_id = OLD.trace_id AND span_id = OLD.span_id
        )
        BEGIN
            UPDATE trace_triage_index_state SET dirty = 1 WHERE id = 1 AND dirty = 0;
        END
    """)


def _triage_index_needs_rebuild(db: sqlite3.Connection) -> bool:
    return bool(
        db.execute(
            "SELECT version != ? OR dirty FROM trace_triage_index_state WHERE id = 1",
            (_TRIAGE_INDEX_VERSION,),
        ).fetchone()[0]
    )


def init_db() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    logger.debug("Initializing database at %s", DB_PATH)
    db = sqlite3.connect(DB_PATH)
    # Retire the materialized browser projection from earlier deployments.
    db.executescript("""
        DROP VIEW IF EXISTS agent_trace_spans;
        DROP VIEW IF EXISTS agent_trace_issues;
        DROP TABLE IF EXISTS triage_trace_members;
        DROP TABLE IF EXISTS triage_trace_sources;
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS spans (
            trace_id TEXT NOT NULL,
            span_id TEXT NOT NULL,
            parent_span_id TEXT,
            name TEXT NOT NULL,
            start_time INTEGER NOT NULL,
            end_time INTEGER,
            status_code INTEGER,
            jira_issue TEXT,
            agent_type TEXT,
            attributes TEXT NOT NULL,
            PRIMARY KEY (trace_id, span_id)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_jira_issue ON spans(jira_issue)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_agent_type ON spans(agent_type)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_start_time ON spans(start_time)")
    db.execute("DROP INDEX IF EXISTS idx_root_spans")
    db.execute("CREATE INDEX IF NOT EXISTS idx_root_spans_v2 ON spans(trace_id, parent_span_id, name)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_parent_name ON spans(parent_span_id, name)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS span_issues (
            trace_id TEXT NOT NULL,
            span_id TEXT NOT NULL,
            jira_issue TEXT NOT NULL,
            PRIMARY KEY (trace_id, span_id, jira_issue)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_span_issues_issue ON span_issues(jira_issue)")
    with contextlib.suppress(sqlite3.OperationalError):
        db.execute("ALTER TABLE spans ADD COLUMN workflow_name TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS idx_workflow_name ON spans(workflow_name)")
    # New in the sustaining split; rows recorded before this stay NULL.
    with contextlib.suppress(sqlite3.OperationalError):
        db.execute("ALTER TABLE spans ADD COLUMN workstream_name TEXT")
    db.execute(
        "UPDATE spans SET workflow_name = json_extract(attributes, '$.\"workflow.name\".stringValue') "
        "WHERE workflow_name IS NULL "
        "AND json_extract(attributes, '$.\"workflow.name\".stringValue') IS NOT NULL"
    )
    # One-off backfill from spans.jira_issue into the new junction table
    if not db.execute("SELECT 1 FROM span_issues LIMIT 1").fetchone():
        cursor = db.execute("SELECT trace_id, span_id, jira_issue FROM spans WHERE jira_issue IS NOT NULL")
        batch = []
        for r in cursor:
            batch.extend((r[0], r[1], stripped) for issue in r[2].split(",") if (stripped := issue.strip()))
            if len(batch) >= 1000:
                db.executemany(
                    "INSERT OR IGNORE INTO span_issues (trace_id, span_id, jira_issue) VALUES (?, ?, ?)",
                    batch,
                )
                batch.clear()
        if batch:
            db.executemany(
                "INSERT OR IGNORE INTO span_issues (trace_id, span_id, jira_issue) VALUES (?, ?, ?)",
                batch,
            )
    _init_triage_index(db)
    rebuild_triage_index = _triage_index_needs_rebuild(db)
    cutoff_ns = (int(time.time()) - RETENTION_DAYS * 86400) * 1_000_000_000
    deleted = db.execute(
        "DELETE FROM span_issues WHERE (trace_id, span_id) IN "
        "(SELECT trace_id, span_id FROM spans WHERE start_time < ?)",
        [cutoff_ns],
    ).rowcount
    if not rebuild_triage_index:
        # Remove references before deleting spans so normal retention doesn't mark the index dirty.
        db.execute(
            "DELETE FROM trace_triage_refs WHERE (trace_id, span_id) IN "
            "(SELECT trace_id, span_id FROM spans WHERE start_time < ?)",
            [cutoff_ns],
        )
    deleted += db.execute("DELETE FROM spans WHERE start_time < ?", [cutoff_ns]).rowcount
    if deleted:
        logger.info("Retention cleanup: removed %d old rows (older than %d days)", deleted, RETENTION_DAYS)
    if rebuild_triage_index:
        logger.info("Rebuilding Temporal triage trace lookup")
        _register_triage_functions(db)
        db.execute("DELETE FROM trace_triage_refs")
        db.execute(_INDEX_TRIAGE_SPANS)
        db.execute(
            "UPDATE trace_triage_index_state SET version = ?, dirty = 0 WHERE id = 1",
            (_TRIAGE_INDEX_VERSION,),
        )
    db.commit()
    db.close()


def _is_truthy(value: str | None) -> bool:
    return value is not None and value.lower() not in ("", "0", "false")


def _name_filter(names: str) -> tuple[str, list[str]]:
    name_list = [n.strip() for n in names.split(",") if n.strip()]
    placeholders = ",".join("?" * len(name_list))
    return f" AND name IN ({placeholders})", name_list


def _get_val(value: dict):
    if not isinstance(value, dict):
        return None
    for k in ("stringValue", "intValue", "boolValue", "doubleValue"):
        if k in value:
            return value[k]
    if "arrayValue" in value and isinstance(value["arrayValue"], dict):
        return [_get_val(v) for v in value["arrayValue"].get("values") or []]
    return None


class SpanRow:
    __slots__ = (
        "agent_type",
        "attributes",
        "end_time",
        "jira_issues",
        "name",
        "parent_span_id",
        "span_id",
        "start_time",
        "status_code",
        "trace_id",
        "workflow_name",
        "workstream_name",
    )

    def __init__(
        self,
        *,
        trace_id,
        span_id,
        parent_span_id,
        name,
        start_time,
        end_time,
        status_code,
        jira_issues,
        agent_type,
        attributes,
        workflow_name=None,
        workstream_name=None,
    ):
        self.trace_id = trace_id
        self.span_id = span_id
        self.parent_span_id = parent_span_id
        self.name = name
        self.start_time = start_time
        self.end_time = end_time
        self.status_code = status_code
        self.jira_issues = jira_issues
        self.agent_type = agent_type
        self.attributes = attributes
        self.workflow_name = workflow_name
        self.workstream_name = workstream_name

    def as_tuple(self):
        return (
            self.trace_id,
            self.span_id,
            self.parent_span_id,
            self.name,
            self.start_time,
            self.end_time,
            self.status_code,
            ",".join(self.jira_issues) if self.jira_issues else None,
            self.agent_type,
            self.attributes,
            self.workflow_name,
            self.workstream_name,
        )


_CAMEL_CASE_RE = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _b64_to_hex(value: str) -> str:
    """Convert a base64-encoded ID to lowercase hex."""
    try:
        return base64.b64decode(value).hex()
    except Exception:
        return value


_TRACE_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_SPAN_ID_RE = re.compile(r"^[0-9a-fA-F]{16}$")


def _normalize_hex_id(value: str, pattern: re.Pattern) -> str:
    """Lowercase a hex trace/span ID so lookups are case-insensitive.

    Only touches values that actually look like the expected hex ID, so
    non-hex or malformed IDs are passed through untouched.
    """
    return value.lower() if pattern.match(value) else value


def _normalize_protobuf_ids(otlp_data: dict) -> None:
    """Convert base64 trace/span IDs produced by MessageToDict to hex in-place."""
    for rs in otlp_data.get("resourceSpans") or []:
        for ss in rs.get("scopeSpans") or []:
            for span in ss.get("spans") or []:
                for key in ("traceId", "spanId", "parentSpanId"):
                    if span.get(key):
                        span[key] = _b64_to_hex(span[key])


def _agent_type_from_name(name: str) -> str:
    return _CAMEL_CASE_RE.sub("_", name.removesuffix("Agent").removesuffix("Analyst")).lower()


def _propagate_agent_types(spans: list[SpanRow]) -> None:
    """Set agent_type on descendant spans by walking down from *Agent spans."""
    agent_types = {s.span_id: s.agent_type for s in spans if s.agent_type and s.span_id}
    if not agent_types:
        return

    children: dict[str, list[SpanRow]] = {}
    for s in spans:
        if s.parent_span_id:
            children.setdefault(s.parent_span_id, []).append(s)

    visited: set[str] = set()

    for span_id, at in agent_types.items():
        if not span_id or span_id in visited:
            continue
        stack = [(span_id, at)]
        while stack:
            curr_id, curr_at = stack.pop()
            if not curr_id or curr_id in visited:
                continue
            visited.add(curr_id)
            for child in children.get(curr_id, []):
                if not child.agent_type:
                    child.agent_type = curr_at
                stack.append((child.span_id, child.agent_type))


def _parse_jira_issues(raw) -> list[str]:
    """Parse jira.issue attribute into a list of issue keys.

    Handles string (possibly comma-delimited) and array values.
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        return [s for v in raw if isinstance(v, str) and (s := v.strip())]
    return [s for part in str(raw).split(",") if (s := part.strip())]


def _propagate_jira_issues(spans: list[SpanRow]) -> None:
    """Distribute jira_issues across all spans sharing the same trace."""
    by_trace: dict[str, list[SpanRow]] = {}
    for s in spans:
        by_trace.setdefault(s.trace_id, []).append(s)

    for trace_spans in by_trace.values():
        all_issues: set[str] = set()
        for s in trace_spans:
            all_issues.update(s.jira_issues)
        if not all_issues:
            continue
        merged = sorted(all_issues)
        for s in trace_spans:
            s.jira_issues = merged


def _extract_spans(otlp_data: dict) -> list[SpanRow]:
    spans = []
    for rs in otlp_data.get("resourceSpans") or []:
        resource = rs.get("resource") or {}
        resource_attrs = {
            a["key"]: a.get("value") or {}
            for a in resource.get("attributes") or []
            if isinstance(a, dict) and "key" in a
        }
        for ss in rs.get("scopeSpans") or []:
            for span in ss.get("spans") or []:
                span_attrs = {
                    a["key"]: a.get("value") or {}
                    for a in span.get("attributes") or []
                    if isinstance(a, dict) and "key" in a
                }
                all_attrs = {**resource_attrs, **span_attrs}
                jira_issues = _parse_jira_issues(_get_val(all_attrs.get("jira.issue")))
                workflow_name = _get_val(all_attrs.get("workflow.name"))
                if issue := _temporal_triage_issue(_get_val(all_attrs.get("temporalWorkflowID"))):
                    jira_issues = jira_issues or [issue]
                    workflow_name = workflow_name or "TriageWorkflow"
                name = span.get("name") or ""
                status = span.get("status") or {}
                status_code = status.get("code")
                if status_code is None:
                    status_code = 0
                elif isinstance(status_code, str):
                    status_code = _STATUS_CODE_NAMES.get(status_code, 0)
                spans.append(
                    SpanRow(
                        trace_id=_normalize_hex_id(span.get("traceId") or "", _TRACE_ID_RE),
                        span_id=_normalize_hex_id(span.get("spanId") or "", _SPAN_ID_RE),
                        parent_span_id=_normalize_hex_id(span.get("parentSpanId") or "", _SPAN_ID_RE),
                        name=name,
                        start_time=int(span.get("startTimeUnixNano") or 0),
                        end_time=int(span.get("endTimeUnixNano") or 0) or None,
                        status_code=int(status_code),
                        jira_issues=jira_issues,
                        agent_type=_agent_type_from_name(name)
                        if name.endswith(("Agent", "Analyst"))
                        else None,
                        attributes=json.dumps(all_attrs),
                        workflow_name=workflow_name,
                        workstream_name=_get_val(all_attrs.get("workstream.name")),
                    )
                )

    _propagate_agent_types(spans)
    _propagate_jira_issues(spans)
    return spans


def ingest_spans(otlp_data: dict) -> int:
    spans = _extract_spans(otlp_data)
    if not spans:
        logger.debug("No spans found in OTLP payload")
        return 0
    db = get_db()
    # Read the flag under the write lock so a concurrent writer can't invalidate the index
    # between this check and the updates below.
    db.execute("BEGIN IMMEDIATE")
    index_was_stale = _triage_index_needs_rebuild(db)
    db.executemany(
        """INSERT OR REPLACE INTO spans
           (trace_id, span_id, parent_span_id, name, start_time, end_time,
            status_code, jira_issue, agent_type, attributes, workflow_name,
            workstream_name)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [s.as_tuple() for s in spans],
    )
    span_keys = [(s.trace_id, s.span_id) for s in spans]
    db.executemany("DELETE FROM trace_triage_refs WHERE trace_id = ? AND span_id = ?", span_keys)
    triage_keys = [(s.trace_id, s.span_id) for s in spans if s.workflow_name == "TriageWorkflow"]
    if triage_keys:
        _register_triage_functions(db)
        db.executemany(_INDEX_TRIAGE_SPANS + " AND trace_id = ? AND span_id = ?", triage_keys)
    db.executemany(
        "DELETE FROM span_issues WHERE trace_id = ? AND span_id = ?",
        span_keys,
    )
    issue_rows = [(s.trace_id, s.span_id, issue) for s in spans for issue in s.jira_issues]
    if issue_rows:
        db.executemany(
            "INSERT OR IGNORE INTO span_issues (trace_id, span_id, jira_issue) VALUES (?, ?, ?)",
            issue_rows,
        )
    # Propagate agent_type to spans missing it in affected traces
    trace_ids = list({s.trace_id for s in spans})
    agent_rows: list = []
    null_rows: list = []
    for i in range(0, len(trace_ids), _SQL_VAR_LIMIT):
        chunk = trace_ids[i : i + _SQL_VAR_LIMIT]
        ph = ",".join("?" * len(chunk))
        agent_rows.extend(
            db.execute(
                f"SELECT trace_id, span_id, agent_type FROM spans "  # noqa: S608
                f"WHERE trace_id IN ({ph}) AND agent_type IS NOT NULL",
                chunk,
            ).fetchall()
        )
        null_rows.extend(
            db.execute(
                f"SELECT trace_id, span_id, parent_span_id FROM spans "  # noqa: S608
                f"WHERE trace_id IN ({ph}) AND agent_type IS NULL",
                chunk,
            ).fetchall()
        )
    if agent_rows and null_rows:
        children: dict[tuple[str, str], list[dict]] = {}
        for row in null_rows:
            if row["parent_span_id"]:
                children.setdefault((row["trace_id"], row["parent_span_id"]), []).append(row)
        updates = []
        for ar in agent_rows:
            stack = list(children.get((ar["trace_id"], ar["span_id"]), []))
            while stack:
                child = stack.pop()
                updates.append((ar["agent_type"], child["trace_id"], child["span_id"]))
                stack.extend(children.get((child["trace_id"], child["span_id"]), []))
        if updates:
            db.executemany(
                "UPDATE spans SET agent_type = ? WHERE trace_id = ? AND span_id = ?",
                updates,
            )

    # Propagate jira_issues to previously-stored spans in the same traces
    all_issues_by_trace: dict[str, set[str]] = {}
    for s in spans:
        if s.jira_issues:
            all_issues_by_trace.setdefault(s.trace_id, set()).update(s.jira_issues)
    if all_issues_by_trace:
        for trace_id, new_issues in all_issues_by_trace.items():
            for issue in new_issues:
                db.execute(
                    "INSERT OR IGNORE INTO span_issues (trace_id, span_id, jira_issue) "
                    "SELECT trace_id, span_id, ? FROM spans WHERE trace_id = ?",
                    (issue, trace_id),
                )

    if not index_was_stale:
        db.execute("UPDATE trace_triage_index_state SET dirty = 0 WHERE id = 1 AND dirty = 1")
    db.commit()
    all_issues = {issue for s in spans for issue in s.jira_issues}
    logger.debug(
        "Ingested %d spans (%d issues)",
        len(spans),
        len(all_issues),
    )
    return len(spans)


def query_issues(*, group_triage: bool = False) -> list[str]:
    db = get_db()
    if group_triage:
        db.execute(_BROWSER_SPANS_VIEW)
        rows = db.execute(
            """SELECT jira_issue FROM (SELECT DISTINCT jira_issue FROM span_issues) issues
               WHERE EXISTS (
                   SELECT 1 FROM span_issues si
                   CROSS JOIN browser_trace_spans s USING (trace_id, span_id)
                   WHERE si.jira_issue = issues.jira_issue
               )
               ORDER BY jira_issue"""
        )
    else:
        rows = db.execute("SELECT DISTINCT jira_issue FROM span_issues ORDER BY jira_issue")
    return [r[0] for r in rows]


def _query_trace_id(db: sqlite3.Connection, trace_id: str, group_triage: bool) -> str:
    trace_id = _normalize_hex_id(trace_id, _TRACE_ID_RE)
    if group_triage:
        row = db.execute(
            "SELECT trace_id FROM grouped_triage_sources WHERE raw_trace_id = ? OR previous_trace_id = ?",
            (trace_id, trace_id),
        ).fetchone()
        if row:
            return row[0]
    return trace_id


def query_spans(issue: str, params: dict) -> list[dict]:
    trace_id = params.get("trace_id")
    if issue == "_" and not trace_id:
        return []
    db = get_db()
    group_triage = params.get("view") in {"grouped", "agents"}
    if group_triage:
        if issue == "_":
            _init_grouped_trace_views(db, trace_id=_normalize_hex_id(trace_id, _TRACE_ID_RE))
        else:
            _init_grouped_trace_views(db, issue=issue)
    spans_table = "grouped_trace_spans" if group_triage else "spans"
    issues_table = "grouped_trace_issues" if group_triage else "span_issues"

    # When issue is '_', query by trace_id directly (no issue association)
    if issue == "_":
        trace_id = _query_trace_id(db, trace_id, group_triage)
        query_bindings: list = [trace_id]
        subquery = "SELECT ? AS trace_id"

        extra_filter = ""
        if since_ns := params.get("since"):
            try:
                extra_filter += " AND start_time >= ?"
                query_bindings.append(int(since_ns))
            except (ValueError, TypeError):
                pass

        if _is_truthy(params.get("error_only")):
            extra_filter += " AND status_code = 2"

        if names := params.get("name"):
            name_clause, name_list = _name_filter(names)
            extra_filter += name_clause
            query_bindings.extend(name_list)

        rows = db.execute(
            f"""SELECT trace_id, span_id, parent_span_id, name, start_time,
                       end_time, status_code, jira_issue, agent_type, attributes
                FROM {spans_table}
                WHERE trace_id IN ({subquery}){extra_filter}
                ORDER BY start_time""",  # noqa: S608
            query_bindings,
        ).fetchall()

        return [
            {
                "trace_id": r["trace_id"],
                "span_id": r["span_id"],
                "parent_span_id": r["parent_span_id"],
                "name": r["name"],
                "start_time": r["start_time"],
                "end_time": r["end_time"],
                "status_code": r["status_code"],
                "jira_issue": r["jira_issue"],
                "agent_type": r["agent_type"],
                "attributes": json.loads(r["attributes"]),
            }
            for r in rows
        ]

    # Find trace IDs via the span_issues junction table, then apply filters on spans
    issue_conditions = ["si.jira_issue = ?"]
    issue_bindings: list = [issue]
    span_conditions: list[str] = []
    span_bindings: list = []

    if agent_type := params.get("agent_type"):
        span_conditions.append("s.agent_type = ?")
        span_bindings.append(agent_type)

    if trace_id := params.get("trace_id"):
        issue_conditions.append("si.trace_id = ?")
        issue_bindings.append(_query_trace_id(db, trace_id, group_triage))

    if names := params.get("name"):
        _, name_list = _name_filter(names)
        placeholders = ",".join("?" * len(name_list))
        span_conditions.append(f"s.name IN ({placeholders})")
        span_bindings.extend(name_list)

    bindings = issue_bindings + span_bindings
    join_where = " AND ".join(issue_conditions)
    span_where = " AND " + " AND ".join(span_conditions) if span_conditions else ""

    if last := params.get("last"):
        try:
            n = max(0, min(int(last), MAX_LAST_TRACES))
        except ValueError:
            return []
        subquery = f"""
            SELECT trace_id FROM (
                SELECT si.trace_id, MIN(s.start_time) as first_start
                FROM {issues_table} si
                JOIN {spans_table} s ON si.trace_id = s.trace_id AND si.span_id = s.span_id
                WHERE {join_where}{span_where}
                GROUP BY si.trace_id
                ORDER BY first_start DESC
                LIMIT ?
            )
        """  # noqa: S608
        query_bindings = [*bindings, n]
    else:
        if span_conditions:
            subquery = f"""
                SELECT DISTINCT si.trace_id
                FROM {issues_table} si
                JOIN {spans_table} s ON si.trace_id = s.trace_id AND si.span_id = s.span_id
                WHERE {join_where}{span_where}
            """  # noqa: S608
        else:
            subquery = f"SELECT DISTINCT trace_id FROM {issues_table} si WHERE {join_where}"  # noqa: S608
        query_bindings = bindings

    extra_filter = ""
    if since_ns := params.get("since"):
        try:
            extra_filter += " AND start_time >= ?"
            query_bindings.append(int(since_ns))
        except (ValueError, TypeError):
            pass

    if _is_truthy(params.get("error_only")):
        extra_filter += " AND status_code = 2"

    if names := params.get("name"):
        name_clause, name_list = _name_filter(names)
        extra_filter += name_clause
        query_bindings.extend(name_list)

    # Fetch spans from matching traces (narrowed to `name`/`error_only` if given)
    rows = db.execute(
        f"""SELECT trace_id, span_id, parent_span_id, name, start_time,
                   end_time, status_code, jira_issue, agent_type, attributes
            FROM {spans_table}
            WHERE trace_id IN ({subquery}){extra_filter}
            ORDER BY start_time""",  # noqa: S608
        query_bindings,
    ).fetchall()

    logger.debug(
        "query_spans(%r, %r) returned %d spans",
        issue,
        params,
        len(rows),
    )
    return [
        {
            "trace_id": r["trace_id"],
            "span_id": r["span_id"],
            "parent_span_id": r["parent_span_id"],
            "name": r["name"],
            "start_time": r["start_time"],
            "end_time": r["end_time"],
            "status_code": r["status_code"],
            "jira_issue": r["jira_issue"],
            "agent_type": r["agent_type"],
            "attributes": json.loads(r["attributes"]),
        }
        for r in rows
    ]


def query_recent_traces(
    since_ns: int, workflow: str | None, limit: int, *, group_triage: bool = False
) -> list[dict]:
    """Return recent traces, including in-progress ones whose root span hasn't arrived yet."""
    db = get_db()
    effective_limit = min(limit, MAX_LAST_TRACES)
    if group_triage:
        _init_grouped_trace_views(db, since=since_ns)
    spans_table = "grouped_trace_spans" if group_triage else "spans"
    issues_table = "grouped_trace_issues" if group_triage else "span_issues"

    # Completed traces: root workflow span exists
    root_conditions = [
        "parent_span_id = ''",
        "name LIKE '%Workflow'",
        "start_time >= ?",
    ]
    root_bindings: list = [since_ns]
    wf_filter = workflow.removesuffix("Workflow").lower() if workflow else None
    if wf_filter:
        root_conditions.append("LOWER(name) LIKE ?")
        root_bindings.append(f"%{wf_filter}%")
    root_where = " AND ".join(root_conditions)

    raw_root_filter = " AND EXISTS (SELECT 1 FROM span_issues si WHERE si.trace_id = s.trace_id)"
    if group_triage:
        raw_root_filter = """
            AND EXISTS (SELECT 1 FROM browser_trace_spans visible
                        WHERE visible.trace_id = s.trace_id AND visible.span_id = s.span_id)
            AND EXISTS (SELECT 1 FROM span_issues si
                        CROSS JOIN browser_trace_spans visible USING (trace_id, span_id)
                        WHERE si.trace_id = s.trace_id)
            AND NOT EXISTS (SELECT 1 FROM grouped_triage_sources t WHERE t.raw_trace_id = s.trace_id)
        """
    root_rows = db.execute(
        f"""SELECT s.trace_id, s.name, s.start_time, s.end_time, s.status_code, s.workstream_name
            FROM spans s INDEXED BY idx_start_time
            WHERE {root_where}{raw_root_filter}
            ORDER BY s.start_time DESC
            LIMIT ?""",  # noqa: S608
        [*root_bindings, effective_limit],
    ).fetchall()
    if group_triage:
        root_rows.extend(
            db.execute(
                f"""SELECT s.trace_id, s.name, s.start_time, s.end_time, s.status_code, s.workstream_name
                    FROM grouped_temporal_spans s
                    WHERE {root_where}
                    ORDER BY s.start_time DESC
                    LIMIT ?""",  # noqa: S608
                [*root_bindings, effective_limit],
            ).fetchall()
        )
        root_rows.sort(key=lambda row: row["start_time"], reverse=True)
        root_rows = root_rows[:effective_limit]

    root_trace_ids = {r["trace_id"] for r in root_rows}

    # In-progress traces: have spans linked to jira issues in the time window
    # but no root Workflow span yet (NOT EXISTS uses idx_root_spans_v2).
    inprog_filter = ""
    inprog_bindings: list = [since_ns]
    inprog_spans = "spans s INDEXED BY idx_start_time"
    root_spans = "spans"
    if wf_filter:
        inprog_filter = " AND LOWER(s.workflow_name) LIKE ?"
        inprog_bindings.append(f"%{wf_filter}%")
    if group_triage:
        # Projected triage traces have a synthetic root as soon as an agent
        # span can be shown. Check for incomplete roots only on raw traces.
        inprog_filter += """
            AND EXISTS (SELECT 1 FROM browser_trace_spans visible
                        WHERE visible.trace_id = s.trace_id AND visible.span_id = s.span_id)
            AND NOT EXISTS (SELECT 1 FROM grouped_triage_sources t WHERE t.raw_trace_id = s.trace_id)
        """
        root_spans = "browser_trace_spans"
    inprog_rows = db.execute(
        f"""SELECT s.trace_id, MIN(s.start_time) as first_start,
                  MAX(s.workflow_name) as workflow_name,
                  MAX(s.workstream_name) as workstream_name
            FROM {inprog_spans}
            JOIN span_issues si ON s.trace_id = si.trace_id AND s.span_id = si.span_id
            WHERE s.start_time >= ?{inprog_filter}
              AND NOT EXISTS (
                SELECT 1 FROM {root_spans} r
                WHERE r.trace_id = s.trace_id AND r.parent_span_id = '' AND r.name LIKE '%Workflow'
              )
            GROUP BY s.trace_id
            HAVING workflow_name IS NOT NULL
            ORDER BY first_start DESC
            LIMIT ?""",  # noqa: S608
        [*inprog_bindings, effective_limit],
    ).fetchall()

    all_trace_ids = list(root_trace_ids | {r["trace_id"] for r in inprog_rows})
    if not all_trace_ids:
        return []

    ph = ",".join("?" * len(all_trace_ids))

    issue_rows = db.execute(
        f"SELECT trace_id, jira_issue FROM {issues_table} WHERE trace_id IN ({ph}) "  # noqa: S608
        "GROUP BY trace_id, jira_issue",
        all_trace_ids,
    ).fetchall()
    issues_by_trace: dict[str, list[str]] = {}
    for ir in issue_rows:
        issues_by_trace.setdefault(ir["trace_id"], []).append(ir["jira_issue"])

    count_rows = db.execute(
        f"SELECT trace_id, COUNT(*) as cnt, "  # noqa: S608
        "SUM(CASE WHEN status_code = 2 THEN 1 ELSE 0 END) as errors "
        f"FROM {spans_table} WHERE trace_id IN ({ph}) GROUP BY trace_id",
        all_trace_ids,
    ).fetchall()
    counts_by_trace = {cr["trace_id"]: cr for cr in count_rows}

    results = []
    for r in root_rows:
        tid = r["trace_id"]
        counts = counts_by_trace.get(tid)
        results.append(
            {
                "trace_id": tid,
                "workflow": r["name"],
                "workstream": r["workstream_name"],
                "issues": sorted(issues_by_trace.get(tid, [])),
                "start_time": r["start_time"],
                "end_time": r["end_time"],
                "status_code": r["status_code"],
                "num_spans": counts["cnt"] if counts else 0,
                "error_count": counts["errors"] if counts else 0,
            }
        )

    for r in inprog_rows:
        tid = r["trace_id"]
        if tid in root_trace_ids:
            continue
        counts = counts_by_trace.get(tid)
        wf_name = r["workflow_name"]
        if wf_name and not wf_name.endswith("Workflow"):
            wf_name = wf_name[0].upper() + wf_name[1:] + "Workflow"
        results.append(
            {
                "trace_id": tid,
                "workflow": wf_name or "(in progress)",
                "workstream": r["workstream_name"],
                "issues": sorted(issues_by_trace.get(tid, [])),
                "start_time": r["first_start"],
                "end_time": None,
                "status_code": 0,
                "num_spans": counts["cnt"] if counts else 0,
                "error_count": counts["errors"] if counts else 0,
            }
        )

    results.sort(key=lambda x: x["start_time"] or 0, reverse=True)
    return results[:effective_limit]


class TraceHandler(BaseHTTPRequestHandler):
    def finish(self):
        try:
            db = getattr(_local, "db", None)
            if db is not None:
                db.close()
                del _local.db
        finally:
            super().finish()

    def do_POST(self):
        if self.path == "/v1/traces":
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                logger.warning("POST /v1/traces rejected: invalid content length")
                self._send_json(400, {"error": "invalid content length"})
                return
            if length <= 0:
                logger.warning("POST /v1/traces rejected: missing content length")
                self._send_json(400, {"error": "missing content length"})
                return
            if length > MAX_PAYLOAD_SIZE:
                logger.warning("POST /v1/traces rejected: payload too large (%d bytes)", length)
                self._send_json(413, {"error": "payload too large"})
                return
            logger.debug("POST /v1/traces content-length=%d", length)
            body = self.rfile.read(length)
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                try:
                    with gzip.GzipFile(fileobj=io.BytesIO(body)) as f:
                        body = f.read(MAX_PAYLOAD_SIZE + 1)
                except (gzip.BadGzipFile, OSError, EOFError):
                    logger.warning("POST /v1/traces rejected: invalid gzip payload")
                    self._send_json(400, {"error": "invalid gzip payload"})
                    return
                if len(body) > MAX_PAYLOAD_SIZE:
                    logger.warning(
                        "POST /v1/traces rejected: decompressed payload too large (%d bytes)",
                        len(body),
                    )
                    self._send_json(413, {"error": "decompressed payload too large"})
                    return
                logger.debug("Decompressed gzip payload to %d bytes", len(body))
            content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip()
            if content_type == "application/x-protobuf":
                try:
                    data = MessageToDict(ExportTraceServiceRequest.FromString(body))
                    # MessageToDict base64-encodes bytes fields (traceId, spanId, …).
                    # Base64 can contain '/' which breaks the UI's #/trace/<issue>/<traceId>
                    # URL routing. Convert to hex to match the OTLP JSON format.
                    _normalize_protobuf_ids(data)
                except Exception:
                    logger.error("POST /v1/traces rejected: invalid protobuf", exc_info=True)
                    self._send_json(400, {"error": "invalid protobuf"})
                    return
            elif content_type == "application/json":
                try:
                    data = json.loads(body)
                except ValueError:
                    logger.warning("POST /v1/traces rejected: invalid JSON")
                    self._send_json(400, {"error": "invalid JSON"})
                    return
            else:
                logger.warning("POST /v1/traces rejected: unsupported content type %s", content_type)
                self._send_json(415, {"error": f"unsupported content type: {content_type}"})
                return
            try:
                count = ingest_spans(data)
            except Exception as e:
                if db := getattr(_local, "db", None):
                    db.rollback()
                logger.exception("Failed to ingest spans")
                self._send_json(500, {"error": f"failed to ingest spans: {e}"})
                return
            logger.info("Accepted %d spans", count)
            self._send_json(200, {"accepted": count})
        else:
            logger.debug("POST %s not found", self.path)
            self._send_json(404, {"error": "not found"})

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        group_triage = params.get("view") in {"grouped", "agents"}

        logger.debug("GET %s params=%r", self.path, params)

        if path == "" or path == "/index.html":
            self._send_file(STATIC_DIR / "index.html")
        elif path.startswith("/static/"):
            rel = path[len("/static/") :]
            filepath = (STATIC_DIR / rel).resolve()
            if not filepath.is_relative_to(STATIC_DIR.resolve()):
                self._send_json(404, {"error": "not found"})
                return
            self._send_file(filepath)
        elif path == "/health":
            self._send_json(200, {"status": "ok"})
        elif path == "/oidc-config.json":
            self._send_json(
                200,
                {
                    "authority": OIDC_AUTHORITY,
                    "client_id": OIDC_CLIENT_ID,
                    "api_url": OIDC_API_URL,
                    "scope": OIDC_SCOPE,
                },
            )
        elif path == "/traces/recent":
            try:
                since_s = int(params.get("since", 10800))
            except ValueError:
                since_s = 10800
            since_ns = (int(time.time()) - since_s) * 1_000_000_000
            workflow = params.get("workflow")
            try:
                limit = max(1, min(int(params.get("limit", 100)), MAX_LAST_TRACES))
            except ValueError:
                limit = 100
            try:
                traces = self._read_traces(
                    query_recent_traces, since_ns, workflow, limit, group_triage=group_triage
                )
            except Exception as e:
                self._send_query_error("query recent traces", e)
                return
            logger.debug("recent_traces returned %d traces", len(traces))
            self._send_json(200, {"traces": traces, "count": len(traces)})
        elif path == "/traces":
            try:
                issues = self._read_traces(query_issues, group_triage=group_triage)
            except Exception as e:
                self._send_query_error("query issues", e)
                return
            logger.debug("Listed %d issues", len(issues))
            self._send_json(200, {"issues": issues})
        elif path.startswith("/traces/"):
            # The UI percent-encodes the issue key, so decode it before matching stored keys.
            issue = unquote(path[len("/traces/") :])
            try:
                spans = self._read_traces(query_spans, issue, params)
            except Exception as e:
                self._send_query_error("query spans", e)
                return
            self._send_json(200, {"spans": spans, "count": len(spans)})
        else:
            logger.debug("GET %s not found", self.path)
            self._send_json(404, {"error": "not found"})

    @staticmethod
    def _read_traces(query, *args, **kwargs):
        deadline = time.monotonic() + QUERY_TIMEOUT_SECONDS
        _local.query_deadline = deadline
        try:
            while True:
                try:
                    try:
                        return query(*args, **kwargs)
                    finally:
                        db = getattr(_local, "db", None)
                        if db is not None:
                            db.close()
                            del _local.db
                except sqlite3.OperationalError as error:
                    if not _is_sqlite_busy(error):
                        raise
                    # Retry without keeping any read locks or granting a new execution budget.
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(remaining, QUERY_BUSY_RETRY_SECONDS))
                    if time.monotonic() >= deadline:
                        raise
        finally:
            del _local.query_deadline

    def _send_query_error(self, operation: str, error: Exception) -> None:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT or _is_sqlite_busy(error):
            logger.warning("Could not %s: %s", operation, error)
            self._send_json(503, {"error": f"could not {operation} before the database deadline"})
        else:
            logger.exception("Failed to %s", operation)
            self._send_json(500, {"error": f"failed to {operation}: {error}"})

    def _send_json(self, code: int, data: dict):
        body = json.dumps(data, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, filepath: Path):
        if not filepath.is_file():
            self._send_json(404, {"error": "not found"})
            return
        try:
            body = filepath.read_bytes()
        except OSError:
            self._send_json(404, {"error": "not found"})
            return
        ext = filepath.suffix.lower()
        content_type = _MIME_TYPES.get(ext, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        logger.info("%s - %s", self.address_string(), format % args)


def main():
    configure_logging()
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), TraceHandler)  # noqa: S104
    if TLS_CERT_FILE and TLS_KEY_FILE:
        import ssl

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(TLS_CERT_FILE, TLS_KEY_FILE)
        server.socket = ctx.wrap_socket(
            server.socket,
            server_side=True,
            do_handshake_on_connect=False,
        )
        logger.info("Trace server listening on port %d (TLS), db: %s", PORT, DB_PATH)
    else:
        logger.info("Trace server listening on port %d, db: %s", PORT, DB_PATH)
    server.serve_forever()


if __name__ == "__main__":
    main()
