#!/usr/bin/env python3
"""
Retry a specific `error_list` entry through its workflow.

Only works for entries pushed by the `ErrorListEntry`-aware agents (i.e. those
carrying `error_id`/`queue`/`task`). Legacy entries pushed before that change,
or entries recorded for a payload that never parsed into a `Task` in the first
place, have no `queue`/`task` to requeue and are reported as non-requeueable.

Historical triage tasks are submitted to Temporal with a stable request ID.
The error entry remains until the request passes admission. Jira labels are left to
the Temporal workflow. Other tasks retain their original Redis retry behavior.

The task's `attempts` counter is reset to 0 before requeuing. By default,
`user_triggered` is set to False to keep acknowledgement and result comments
for maintainers low. Requeued tasks still go to the priority (`_todo`) twin
of their queue. Only workflow-specific `ymir_*` labels are removed from the
Jira issue before enqueueing (e.g. requeueing a backport failure clears
backport labels only, preserving reproducer results and `ymir_todo` triggers).
Cleanup runs in the MCP gateway using its Jira credentials; if it fails, the
entry stays in error_list and no task is enqueued.
Pass `--user-triggered` to opt into maintainer-triggered comments and labels.

For downstream retries, the entry is located and its replacement task computed client-side (a
plain LRANGE + local JSON parsing) rather than inside Redis: scanning and
JSON-decoding the whole (cumulative, potentially large) error_list from
within a Lua script would block the single-threaded server for everyone else
using it. The actual remove-from-error_list and push-to-target-queue then
happen as a single atomic Lua script (`EVAL`) so a failure or a racing
concurrent invocation can't leave the task duplicated (both still in
error_list and requeued) or double-enqueued. That script treats the entry
and task as opaque strings it never decodes — Redis's Lua `cjson` can't tell
an empty JSON array from an empty object, so decoding and re-encoding the
task would risk silently corrupting typed list fields (e.g.
`RebaseData.consolidated_issues`). The (potentially large) entry/task strings
are staged into temporary Redis keys via `valkey-cli -x` (stdin) rather than
passed as `oc exec`/subprocess command-line arguments, which have far lower
size limits than a Redis value.

Usage:
    make requeue-error ERROR_ID=42                       # priority requeue, fewer comments
    make requeue-error ERROR_ID=42 USER_TRIGGERED=true   # priority/user-triggered requeue
    python3 scripts/requeue_error.py 42                  # same, run directly
    python3 scripts/requeue_error.py 42 --user-triggered # priority/user-triggered
    python3 scripts/requeue_error.py 42 --dry-run         # show the plan, don't mutate anything
"""

import argparse
import contextlib
import hashlib
import json
import re
import secrets
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from error_list import fetch_via_oc, to_elements, try_json

# Labels owned by each workflow — only these are cleared on requeue so that
# unrelated workflows' triggers and terminal labels are preserved.
_WORKFLOW_LABELS: dict[str, set[str]] = {
    "rebase": {
        "ymir_rebased",
        "ymir_rebase_errored",
        "ymir_rebase_failed",
        "ymir_rebase_sibling",
        "ymir_rebase_waiting_for_siblings",
        "ymir_consolidated",
        "ymir_consolidate_base",
        "ymir_consolidate_next",
        "ymir_merged",
    },
    "backport": {
        "ymir_backported",
        "ymir_backport_errored",
        "ymir_backport_failed",
    },
    "rebuild": {
        "ymir_rebuilt",
        "ymir_rebuild_errored",
        "ymir_rebuild_failed",
    },
    "reproducer": {
        "ymir_reproducer_in_progress",
        "ymir_reproducer_created",
        "ymir_reproducer_failed",
        "ymir_reproducer_errored",
        "ymir_reproducer_not_reproducible",
        "ymir_reproducer_already_exists",
    },
}


def _workflow_from_queue(queue_name: str) -> str:
    """Derive the workflow name from a queue name (e.g. 'backport_queue_c9s_todo' -> 'backport')."""
    name = queue_name.removesuffix("_todo")
    for prefix in ("triage", "rebase", "backport", "rebuild", "reproducer", "merge_consolidation"):
        if name.startswith(prefix):
            return "rebase" if prefix == "merge_consolidation" else prefix
    return ""


def _labels_to_clear(queue_name: str) -> set[str]:
    """Return the labels the downstream queue's workflow owns."""
    return _WORKFLOW_LABELS.get(_workflow_from_queue(queue_name), set()).copy()


# Run in the gateway so Jira credentials stay in the cluster. The script
# receives the target labels as a JSON list in sys.argv[2]; only those are
# removed, preserving unrelated workflows' labels.
_CLEAR_YMIR_LABELS_PYTHON = """
import json
import os
import sys

import requests

from ymir.common.base_utils import get_jira_auth_headers

target_labels = set(json.loads(sys.argv[2]))
url = os.environ["JIRA_URL"].rstrip("/") + "/rest/api/3/issue/" + sys.argv[1]
headers = get_jira_auth_headers()
response = requests.get(url, params={"fields": "labels"}, headers=headers, timeout=30)
response.raise_for_status()
labels = response.json()["fields"]["labels"]
removals = [{"remove": label} for label in labels if label in target_labels]
if removals:
    response = requests.put(url, json={"update": {"labels": removals}}, headers=headers, timeout=30)
    response.raise_for_status()
"""


def clear_ymir_labels(jira_issue: str, deployment: str, target_labels: set[str]) -> None:
    """Clear workflow-specific labels before making the task available to an agent."""
    if not target_labels:
        return
    labels_json = json.dumps(sorted(target_labels))
    cmd = ["oc", "exec", "-i", f"deployment/{deployment}", "--", "python3", "-", jira_issue, labels_json]
    try:
        proc = subprocess.run(  # noqa: S603
            cmd, input=_CLEAR_YMIR_LABELS_PYTHON.encode(), capture_output=True, timeout=90
        )
    except (OSError, subprocess.TimeoutExpired):
        sys.exit(f"error: could not clear Ymir labels for {jira_issue}; nothing requeued.")
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()[:500]
        detail = f": {stderr}" if stderr else ""
        sys.exit(
            f"error: failed to clear Ymir labels for {jira_issue} via {deployment} "
            f"(exit {proc.returncode}){detail}. Nothing requeued."
        )


def run_valkey_cli(deployment: str, args: list[str], stdin: bytes | None = None) -> str:
    # No command-line logging here: `args`/`stdin` can carry a full task/error
    # record (traceback, metadata), and the caller already prints a safe,
    # human-level summary of what's about to happen before invoking this.
    exec_flags = ["-i"] if stdin is not None else []
    cmd = [
        "oc",
        "exec",
        *exec_flags,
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
        *args,
    ]
    try:
        proc = subprocess.run(cmd, input=stdin, capture_output=True, timeout=60)  # noqa: S603
    except OSError as e:
        sys.exit(f"error: failed to run `oc` ({e}).")
    except subprocess.TimeoutExpired:
        sys.exit("error: `oc exec` timed out. Check cluster connectivity / VPN.")
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace")
        sys.exit(f"error: valkey-cli command failed (exit {proc.returncode}): {stderr.strip()[:300]}")
    return proc.stdout.decode("utf-8", errors="replace")


def find_entry(blob: str, error_id: int) -> tuple[str, dict] | None:
    for raw in to_elements(blob):
        obj = try_json(raw)
        if isinstance(obj, dict) and obj.get("error_id") == error_id:
            return raw, obj
    return None


# Removes the pre-staged raw entry from the source list and, only if that
# removal actually found and deleted something, pushes the pre-staged task
# onto the target list. Both values are read via GET (opaque strings — never
# JSON-decoded, see module docstring) from temporary keys that are always
# cleaned up before returning, win or lose.
#
# LREM has to run before LPUSH so only the invocation that actually removes
# the entry proceeds to push it (that's what makes concurrent requeues of the
# same error_id race-safe). But Redis doesn't roll back a script's earlier
# writes just because a later command errors — so if LPUSH then failed (e.g.
# the target key exists with the wrong type), the entry would be gone from
# `source` forever without ever reaching `target`. Guard against that with
# redis.pcall (catches the error instead of aborting the script) and, on
# failure, push the entry back onto `source` rather than lose it.
_ATOMIC_REQUEUE_LUA = """
local raw = redis.call('GET', KEYS[3])
local task_json = redis.call('GET', KEYS[4])
local result = 0
if raw and task_json then
    local removed = redis.call('LREM', KEYS[1], 1, raw)
    if removed == 1 then
        local reply = redis.pcall('LPUSH', KEYS[2], task_json)
        if type(reply) == 'table' and reply.err then
            redis.call('LPUSH', KEYS[1], raw)
            result = -1
        else
            result = 1
        end
    end
end
redis.call('DEL', KEYS[3], KEYS[4])
return result
"""


# Safety net for staging keys: the Lua script always DELs them on the happy
# path, but if a SET or the EVAL itself fails, best-effort cleanup (below)
# might not run either (e.g. the process gets killed) — a bounded TTL is the
# backstop that guarantees they can't accumulate in Valkey forever.
_STAGING_KEY_TTL_SECONDS = 300


def _stage_value(deployment: str, key: str, value: str) -> None:
    """Write `value` to `key` via stdin (avoids argv size limits), with a TTL."""
    run_valkey_cli(deployment, ["-x", "SET", key], stdin=value.encode())
    run_valkey_cli(deployment, ["EXPIRE", key, str(_STAGING_KEY_TTL_SECONDS)])


def _cleanup_staging_keys(deployment: str, *keys: str) -> None:
    """Best-effort delete — the TTL above is the real safety net, so a failure
    here (e.g. the same outage that broke the operation we're cleaning up
    after) is swallowed rather than masking the original error."""
    with contextlib.suppress(SystemExit):
        run_valkey_cli(deployment, ["DEL", *keys])


def atomic_requeue(
    deployment: str, source_queue: str, target_queue: str, raw_entry: str, task_json: str, error_id: int
) -> int:
    """Atomically move `raw_entry` off `source_queue` and `task_json` onto `target_queue`.

    `raw_entry`/`task_json` are staged into temporary keys via stdin
    (`valkey-cli -x`) rather than passed as command-line arguments, since
    either can be arbitrarily large; the Lua script only ever receives small
    key names. A random suffix keeps concurrent requeues of the same
    error_id from sharing staging keys, and a bounded TTL plus best-effort
    cleanup on failure keep a broken SET/EVAL from leaking them permanently.

    Returns:
       1 — moved successfully
       0 — `raw_entry` was no longer in `source_queue` (e.g. another
           invocation already requeued or removed it first); nothing pushed
      -1 — the push to `target_queue` itself failed (e.g. wrong type on that
           key); the entry was put back onto `source_queue`, nothing lost
    """
    token = secrets.token_hex(8)
    entry_key = f"tmp:requeue_error:{error_id}:{token}:entry"
    task_key = f"tmp:requeue_error:{error_id}:{token}:task"
    try:
        _stage_value(deployment, entry_key, raw_entry)
        _stage_value(deployment, task_key, task_json)
        out = run_valkey_cli(
            deployment,
            ["EVAL", _ATOMIC_REQUEUE_LUA, "4", source_queue, target_queue, entry_key, task_key],
        )
    except SystemExit:
        _cleanup_staging_keys(deployment, entry_key, task_key)
        raise
    return int(out.strip())


def triage_request_id(
    source_queue: str, raw_entry: str, error_id: int, bucket: str = "standard", generation: int = 0
) -> str:
    """Use the same update ID when retrying an ambiguous submission."""
    digest = hashlib.sha256(f"{source_queue}\0{raw_entry}".encode()).hexdigest()
    return f"error-list:{error_id}:admission:{bucket}:{generation}:{digest}"


def submit_triage(
    deployment: str,
    issue: str,
    request_id: str,
    user_triggered: bool,
    triage_only: bool,
    force_cve_triage: bool,
    bucket: str = "standard",
) -> None:
    cmd = [
        "oc",
        "exec",
        f"deployment/{deployment}",
        "--",
        "python3",
        "-m",
        "ymir.agents.triage.admin",
        "submit",
        issue,
        "--request-id",
        request_id,
        "--wait-for-admission",
        "--json",
    ]
    if user_triggered:
        cmd.append("--user-triggered")
    if triage_only:
        cmd.append("--triage-only")
    if force_cve_triage:
        cmd.append("--force-cve-triage")
    if bucket != "standard":
        cmd.extend(["--bucket", bucket])
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=90)  # noqa: S603
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.exit(
            f"error: Temporal submission could not be confirmed ({exc}); error entry retained. "
            "Retry with the same error ID."
        )
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:500]
        sys.exit(
            f"error: Temporal submission failed: {detail}; error entry retained. "
            "Retry with the same error ID."
        )
    try:
        result = json.loads(proc.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        sys.exit(
            "error: invalid Temporal admission response; error entry retained. Retry with the same error ID."
        )
    if not isinstance(result, dict) or result.get("status") != "admitted":
        detail = result.get("detail") or result.get("status") if isinstance(result, dict) else None
        sys.exit(
            f"error: Temporal did not admit the request ({detail or 'unknown response'}); "
            "error entry retained. Retry with the same error ID and correct --bucket if needed."
        )


def remove_entry(deployment: str, source_queue: str, raw_entry: str, error_id: int) -> int:
    """Remove only the accepted entry, staging it to avoid argument-size limits."""
    entry_key = f"tmp:requeue_error:{error_id}:{secrets.token_hex(8)}:entry"
    try:
        _stage_value(deployment, entry_key, raw_entry)
        out = run_valkey_cli(
            deployment,
            [
                "EVAL",
                """
local raw = redis.call('GET', KEYS[2])
local removed = 0
if raw then removed = redis.call('LREM', KEYS[1], 1, raw) end
redis.call('DEL', KEYS[2])
return removed
""",
                "2",
                source_queue,
                entry_key,
            ],
        )
        return int(out.strip())
    except (SystemExit, ValueError):
        _cleanup_staging_keys(deployment, entry_key)
        raise


def prepare_requeue_task(task: dict, source_queue: str, user_triggered: bool) -> tuple[str, str]:
    """Reset a task and send it to the priority queue, with optional maintainer feedback."""
    task["attempts"] = 0
    task["user_triggered"] = user_triggered
    target_queue = source_queue if source_queue.endswith("_todo") else f"{source_queue}_todo"
    return target_queue, json.dumps(task)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "error_id", type=int, help="error_id of the entry to requeue (see `make show-error-list`)"
    )
    ap.add_argument("--queue", default="error_list", help="Source Valkey list name (default: error_list)")
    ap.add_argument(
        "--deployment", default="valkey", help="OpenShift deployment running valkey (default: valkey)"
    )
    ap.add_argument(
        "--jira-deployment",
        default="mcp-gateway",
        help="Deployment with Jira credentials used to clear Ymir labels (default: mcp-gateway)",
    )
    ap.add_argument(
        "--triage-deployment", default="triage-controller", help="Temporal triage controller deployment"
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plan without submitting it or changing the error list",
    )
    ap.add_argument(
        "--user-triggered",
        action="store_true",
        help="Set user_triggered=true for maintainer comments and labels (priority queue either way)",
    )
    ap.add_argument("--bucket", choices=("standard", "sustaining"), help="Override the triage bucket")
    ap.add_argument(
        "--retry-generation",
        type=int,
        default=0,
        help="Use a new generation after a confirmed rejection (default: 0)",
    )
    args = ap.parse_args()
    if args.retry_generation < 0:
        ap.error("--retry-generation must be non-negative")

    blob = fetch_via_oc(args.queue, args.deployment)
    found = find_entry(blob, args.error_id)
    if found is None:
        sys.exit(f"error: no entry with error_id={args.error_id} found in {args.queue}")
    raw, entry = found

    target_queue = entry.get("queue")
    task = entry.get("task")
    metadata = task.get("metadata") or {} if isinstance(task, dict) else {}
    if not isinstance(metadata, dict):
        metadata = {}
    jira_issue = (
        metadata.get("jira_issue") or metadata.get("issue") or (entry.get("error") or {}).get("jira_issue")
    )
    if isinstance(jira_issue, dict):
        jira_issue = jira_issue.get("key")
    if not isinstance(target_queue, str) or not isinstance(task, dict) or not task:
        sys.exit(
            f"error: entry {args.error_id} ({jira_issue}) has no requeueable task "
            "(legacy entry, or a payload that never parsed into a Task) — nothing to requeue."
        )

    if not isinstance(jira_issue, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", jira_issue):
        sys.exit(f"error: entry {args.error_id} has no valid Jira issue key; nothing requeued.")

    if _workflow_from_queue(target_queue) == "triage":
        bucket = args.bucket or (
            "sustaining" if target_queue.removesuffix("_todo").endswith("_sustaining") else "standard"
        )
        request_id = triage_request_id(args.queue, raw, args.error_id, bucket, args.retry_generation)
        triage_only = task.get("triage_only") is True
        force_cve_triage = metadata.get("force_cve_triage") is True
        print(f"Submitting error_id={args.error_id} ({jira_issue}) to Temporal (request {request_id})")
        if args.dry_run:
            print(f"[dry-run] Would submit via {args.triage_deployment}, then remove from {args.queue}.")
            return
        arguments = (
            args.triage_deployment,
            jira_issue,
            request_id,
            args.user_triggered,
            triage_only,
            force_cve_triage,
        )
        if bucket == "standard":
            submit_triage(*arguments)
        else:
            submit_triage(*arguments, bucket=bucket)
        try:
            removed = remove_entry(args.deployment, args.queue, raw, args.error_id)
        except (SystemExit, ValueError) as exc:
            sys.exit(
                f"error: Temporal admitted the request but removing the entry failed: {exc}. "
                f"Request ID: {request_id}"
            )
        if not removed:
            sys.exit(
                f"error: Temporal admitted the request, but entry {args.error_id} was no longer "
                f"in {args.queue}. Request ID: {request_id}"
            )
        print(f"✓ Admitted by Temporal and removed from {args.queue}.")
        return

    old_attempts = task.get("attempts", 0)
    labels_to_remove = _labels_to_clear(target_queue)
    target_queue, task_json = prepare_requeue_task(task, target_queue, args.user_triggered)

    print(
        f"Requeuing error_id={args.error_id} ({jira_issue}) onto '{target_queue}' "
        f"(attempts {old_attempts} -> 0, user_triggered -> {str(args.user_triggered).lower()})"
    )
    if args.dry_run:
        print(
            f"[dry-run] Would remove {len(labels_to_remove)} workflow-specific ymir labels "
            f"from {jira_issue} via {args.jira_deployment}."
        )
        print(f"[dry-run] Would atomically remove from {args.queue} and LPUSH {target_queue}: {task_json}")
        return

    clear_ymir_labels(jira_issue, args.jira_deployment, labels_to_remove)
    result = atomic_requeue(args.deployment, args.queue, target_queue, raw, task_json, args.error_id)
    if result == 0:
        sys.exit(
            f"error: entry {args.error_id} was no longer in {args.queue} "
            "(already requeued or removed by another invocation) — nothing pushed."
        )
    if result == -1:
        sys.exit(
            f"error: entry {args.error_id} could not be pushed onto {target_queue} "
            f"(e.g. wrong type at that key) — it was left in {args.queue}, nothing lost."
        )
    print(f"✓ Requeued onto {target_queue} and removed from {args.queue}.")


if __name__ == "__main__":
    main()
