# Jira Label-Based Workflow Routing

This document describes how Jira labels control workflow routing through the processing pipeline.

## Label State Machine

```mermaid
stateDiagram-v2
    [*] --> New: Issue Created
    New --> TriagedBackport: ymir_triaged_backport
    New --> TriagedRebase: ymir_triaged_rebase
    New --> Triaged: ymir_triaged
    TriagedBackport --> Success: ymir_backported
    TriagedBackport --> Failed: ymir_backport_failed
    TriagedBackport --> Errored: ymir_backport_errored
    TriagedRebase --> Success: ymir_rebased
    TriagedRebase --> Failed: ymir_rebase_failed
    TriagedRebase --> Errored: ymir_rebase_errored
    Success --> Merged: ymir_merged
    Success --> MRClosed: ymir_mr_closed (MR closed without merge)
    Failed --> Retry: ymir_retry_needed
    Errored --> Attention: ymir_needs_attention
    Retry --> New: Retry Processing
    MRClosed --> New: ymir_todo (manual)
    Merged --> [*]
    Triaged --> [*]
```

## Redis Queue Routing

```mermaid
flowchart TD
    FETCH[Jira Issue Fetcher]

    FETCH -->|No Ymir labels<br/>OR ymir_retry_needed<br/>OR ymir_todo added by RH-Employee| TRIAGE[triage_queue]

    TRIAGE --> TRIAGE_AGENT[Triage Agent]

    TRIAGE_AGENT -->|Resolution.REBASE<br/>RHEL 8/9| REBASE_C9S[rebase_queue_c9s]
    TRIAGE_AGENT -->|Resolution.REBASE<br/>RHEL 10+| REBASE_C10S[rebase_queue_c10s]
    TRIAGE_AGENT -->|Resolution.BACKPORT<br/>RHEL 8/9| BACKPORT_C9S[backport_queue_c9s]
    TRIAGE_AGENT -->|Resolution.BACKPORT<br/>RHEL 10+| BACKPORT_C10S[backport_queue_c10s]
    TRIAGE_AGENT -->|Resolution.CLARIFICATION| CLARIFY[clarification_needed_queue]
    TRIAGE_AGENT -->|Resolution.OPEN_ENDED_ANALYSIS| ANALYSIS[open_ended_analysis_list]
    TRIAGE_AGENT -->|Resolution.ERROR| ERROR[error_list]

    REBASE_C9S --> REBASE_AGENT[Rebase Agent]
    REBASE_C10S --> REBASE_AGENT
    BACKPORT_C9S --> BACKPORT_AGENT[Backport Agent]
    BACKPORT_C10S --> BACKPORT_AGENT

    REBASE_AGENT -->|Success| COMPLETED_R[completed_rebase_list]
    REBASE_AGENT -->|Failed/Error| ERROR
    BACKPORT_AGENT -->|Success| COMPLETED_B[completed_backport_list]
    BACKPORT_AGENT -->|Failed/Error| ERROR

    style TRIAGE fill:#fff9c4
    style REBASE_C9S fill:#e1f5fe
    style REBASE_C10S fill:#e1f5fe
    style BACKPORT_C9S fill:#f3e5f5
    style BACKPORT_C10S fill:#f3e5f5
    style ERROR fill:#ffcdd2
    style COMPLETED_R fill:#c8e6c9
    style COMPLETED_B fill:#c8e6c9
```

## Label Reference

### Status Labels

| Label | Added When | Removed When | Next State |
|-------|------------|--------------|------------|
| `ymir_triaged_rebase` | Triage resolves as rebase | On retry (all labels cleared) | `ymir_rebased` or `ymir_rebase_failed` |
| `ymir_triaged_backport` | Triage resolves as backport | On retry (all labels cleared) | `ymir_backported` or `ymir_backport_failed` |
| `ymir_triaged_rebuild` | Triage resolves as rebuild | On retry (all labels cleared) | `ymir_rebuilt` or `ymir_rebuild_failed` |
| `ymir_triaged_deferred_backport` | Triage resolves as backport while the package sets `auto_processing.mode: triage_only` | On retry (all labels cleared) | Terminal; no fix task queued. Add `ymir_todo` to run the full pipeline. |
| `ymir_triaged_deferred_rebase` | Triage resolves as rebase while the package sets `auto_processing.mode: triage_only` | On retry (all labels cleared) | Terminal; no fix task queued. Add `ymir_todo` to run the full pipeline. |
| `ymir_triaged_deferred_rebuild` | Triage resolves as rebuild while the package sets `auto_processing.mode: triage_only` | On retry (all labels cleared) | Terminal; no fix task queued. Add `ymir_todo` to run the full pipeline. |
| `ymir_triaged_not_affected` | Triage resolves as not-affected | On retry (all labels cleared) | Terminal; also enqueues reproducer under AUTO_CHAIN |
| `ymir_triaged` | Triage resolves as open-ended-analysis | On retry (all labels cleared) | Terminal state |
| `ymir_rebased` | Rebase success | On retry (all labels cleared) | `ymir_merged` |
| `ymir_backported` | Backport success | On retry (all labels cleared) | `ymir_merged` |
| `ymir_reproducer_in_progress` | Reproducer agent starts | Terminal reproducer label | `ymir_reproducer_*` |
| `ymir_reproducer_created` | New/adapted test MR opened | Never | Terminal |
| `ymir_reproducer_already_exists` | Existing test verified on this stream | Never | Terminal |
| `ymir_reproducer_not_reproducible` | Could not reproduce after iterations | Never | Terminal |
| `ymir_reproducer_failed` / `_errored` | Reproducer failure / exhausted retries | Never | Terminal |
| `ymir_merged` | MR merged | Never | Final state |
| `ymir_mr_closed` | MR closed without merge (additive, existing labels preserved) | On retry (all labels cleared) | Dormant — human adds `ymir_todo` to re-trigger |

### Confidence Labels

| Label | Meaning |
|-------|---------|
| `ymir_applicability_confidence_low` | Applicability evidence is incomplete or conflicting |
| `ymir_applicability_confidence_medium` | Evidence supports the conclusion with an important inference or verification gap |
| `ymir_applicability_confidence_high` | Direct target-source evidence and relevant build or execution paths support the conclusion |

Triage replaces the previous confidence label when a run completes, including
runs whose comments are suppressed. A completion without an applicability
assessment removes all three labels. Normal triage startup also clears them
with other prior `ymir_*` labels. Dry runs do not update them.

These labels record an assessment, not workflow state. The triage duplicate
guard ignores them, so a rebase primary requeued after its siblings finish still
runs even though it already carries a confidence label. Abandoned-task recovery
ignores them too, so a worker killed between the confidence write and the
terminal label is still retried.

### Error Labels

| Label | Meaning | Blocks Retry? | Action |
|-------|---------|---------------|--------|
| `ymir_needs_attention` | Human intervention needed | ✅ Yes | Fix issue, remove label, add `ymir_retry_needed` |
| `ymir_triage_errored` | Triage failed | ✅ Yes | Check error_list |
| `ymir_rebase_errored` | Rebase error | ✅ Yes | Check Jira comment |
| `ymir_backport_errored` | Backport error | ✅ Yes | Check Jira comment |
| `ymir_rebase_failed` | Rebase unsuccessful | ❌ No | May auto-retry |
| `ymir_backport_failed` | Backport unsuccessful | ❌ No | May auto-retry |

### Control Labels

| Label | Purpose | Effect |
|-------|---------|--------|
| `ymir_retry_needed` | Trigger retry | Forces reprocessing |
| `ymir_manual_branch_needed` | Target branch must be created manually | Added alongside the triage resolution on the primary and consolidated siblings when `branch_creation.automatic: false` blocks work. Prevents abandoned-task recovery. Create the branch and add `ymir_todo` to the primary; re-triage clears the hold label as part of normal label cleanup. |
| `ymir_triaged` | Triage completed, no automated follow-up | Terminal state |
| `ymir_todo` | Maintainer-facing trigger for an e2e run | Fetcher swaps it for `ymir_triage_in_progress` on enqueue; only honored when the changelog shows the label was added by a member of the `Red Hat Employee` Jira group (verified per-issue, not via JQL). The triage run posts an ack comment and a result comment so the requester gets feedback. Automatic runs remain quiet for normal results, but error comments are posted once after the final retry regardless of trigger. A `ymir_todo` run always executes the full pipeline, even when the package sets `auto_processing.mode: triage_only`. |
| `ymir_todo_triage` | Maintainer-facing trigger for a triage-only run | Same author verification and atomic flip as `ymir_todo`, but the run stops after triage: the resolution is recorded with `ymir_triaged_deferred_*` and no fix task is queued. Overrides `auto_processing.mode` in either direction. If both `ymir_todo` and `ymir_todo_triage` are present, an authorized `ymir_todo` wins and both labels are consumed; an unauthorized `ymir_todo` is removed on its own and the authorized triage-only request still runs. |
| `ymir_triage_only` | Persisted per-issue triage-only intent | Stamped by the fetcher when it consumes `ymir_todo_triage`, and read by the triage agent and the postponement sweeps. It keeps an automatic re-entry (sweep re-queue, crash retry, consolidation re-triage) triage-only, so a postponement cannot silently start the fix pipeline for a package configured for full processing. Removed when the fetcher consumes a `ymir_todo` label (the explicit full-pipeline request) and by the triage agent's label cleanup on a user-triggered full run. |
| `ymir_consolidate_base` | Mark a backport MR for consolidation (base) | Paired with `ymir_consolidate_next` on another issue for the same package/branch. The fetcher matches the pair, submits a targeted consolidation job, removes both labels, and posts comments. |
| `ymir_consolidate_next` | Mark a backport MR for consolidation (next) | Must be on a different issue than `ymir_consolidate_base`, for the same package/branch. |
| `ymir_cli_triage` | Usage-tracking marker for CLI runs | Set at the start of a user-triggered CLI triage run. Prevents the fetcher from picking up the same issue in parallel. Persists on success as a usage-tracking marker; removed on failure so the fetcher can re-process the issue. Covered by the fetcher's stale-label recovery (IN_FLIGHT_LABELS) to handle SIGKILL/OOM. |
| `ymir_todo_reproducer` | Maintainer-facing trigger for a reproducer-only re-run | Same author verification as `ymir_todo`. The fetcher builds the reproducer task from Jira fields and the newest triage result comment (or flags it to read the fix MR), removes the label, then pushes it to `reproducer_queue_todo` with `user_triggered=True`. It runs even when the package's `ymir.yaml` doesn't enable the reproducer (`run_when_disabled`). Modular issues and issues without a Downstream Component Name are skipped and the label removed. An authorized `ymir_todo` or `ymir_todo_triage` runs first and leaves this label; triage removes it when it queues the reproducer itself. A task still waiting in a queue holds it back; `error_list` and open-ended entries don't. Details in [reproducer_architecture.md](docs/reproducer_architecture.md#reproducer-only-re-run-ymir_todo_reproducer). |

### GitLab MR Labels

These labels are applied to GitLab merge requests (not Jira issues):

| Label | Purpose | Effect |
|-------|---------|--------|
| `ymir_backport` | Marks an MR as a backport | Used by the consolidation agent to discover candidate MRs |
| `ymir_rebuild` | Marks an MR as a rebuild | Used by the consolidation agent to discover rebuild MRs for backport+rebuild consolidation |
| `ymir_reproducer` | Marks a tests-repo MR as a Ymir reproducer | Used to find existing open test MRs for cross-stream reuse/adapt |
| `ymir_consolidated` | Marks an MR that has been folded into a consolidated MR | The MR stays open but is excluded from future consolidation searches |
| `ymir_mr_closure_handled` | Marks a closed MR that Phase 2 has processed | Prevents the mr-cleanup script from re-processing the same MR |

## Queue Types Summary

| Queue | Type | Triggers | Labels Added | Status |
|-------|------|----------|--------------|--------|
| `triage_queue` | Input | No labels OR `ymir_retry_needed` | `ymir_triage_in_progress` (set by fetcher atomic flip for retry/todo, or by agent at triage start for fresh issues) | Active |
| `triage_queue_delayed` | Delayed (ZSET) | Transient triage or Jira label-write failure | Keeps `ymir_triage_in_progress`; due retries return to their normal or priority queue | Active |
| `triage_queue_todo` | Input (priority) | `ymir_todo` | Same as `triage_queue`. The triage agent BRPOPs `[triage_queue_todo, triage_queue]`, so ymir_todo tasks jump ahead of fresh/retry tasks. | Active |
| `rebase_queue_c9s` | Input | Resolution=REBASE, RHEL 8/9 | `ymir_triaged_rebase` | Active (AUTO_CHAIN only) |
| `rebase_queue_c9s_todo` | Input (priority) | Resolution=REBASE, RHEL 8/9 (ymir_todo) | Same as `rebase_queue_c9s`. The rebase agent BRPOPs `[rebase_queue_c9s_todo, rebase_queue_c9s]`. | Active (AUTO_CHAIN only) |
| `rebase_queue_c10s` | Input | Resolution=REBASE, RHEL 10+ | `ymir_triaged_rebase` | Active (AUTO_CHAIN only) |
| `rebase_queue_c10s_todo` | Input (priority) | Resolution=REBASE, RHEL 10+ (ymir_todo) | Same as `rebase_queue_c10s`. The rebase agent BRPOPs `[rebase_queue_c10s_todo, rebase_queue_c10s]`. | Active (AUTO_CHAIN only) |
| `backport_queue_c9s` | Input | Resolution=BACKPORT, RHEL 8/9 | `ymir_triaged_backport` | Active (AUTO_CHAIN only) |
| `backport_queue_c10s` | Input | Resolution=BACKPORT, RHEL 10+ | `ymir_triaged_backport` | Active (AUTO_CHAIN only) |
| `rebase_queue` | Input | (Not actively enqueued) | `ymir_triaged_rebase` | Legacy (checked for deduplication) |
| `backport_queue` | Input | (Not actively enqueued) | `ymir_triaged_backport` | Legacy (checked for deduplication) |
| `clarification_needed_queue` | Input | Resolution=CLARIFICATION | `ymir_needs_attention` | Active (AUTO_CHAIN only) |
| `error_list` | Output | Any error | `ymir_*_errored` | Active |
| `open_ended_analysis_list` | Output | Resolution=OPEN_ENDED_ANALYSIS | `ymir_triaged` | Active (AUTO_CHAIN only) |
| `reproducer_queue` | Input | Triage auto-enqueue (`TRIAGE_ENQUEUE_REPRODUCER`) or `make trigger-reproducer` | `ymir_reproducer_in_progress` → terminal `ymir_reproducer_*` | Active when auto-enqueue enabled |
| `reproducer_queue_todo` | Input (priority) | Same when `user_triggered` / `USER_TRIGGERED=true`, or `ymir_todo_reproducer` added by an RH employee | Same as `reproducer_queue` | Active when auto-enqueue enabled |
| `reproducer_queue_delayed` | Delayed (ZSET) | Retryable TF infra (`retryable_error`) | Keeps `ymir_reproducer_in_progress` until retry completes | Active |
| `completed_rebase_list` | Output | Rebase success | `ymir_rebased` | Active |
| `completed_backport_list` | Output | Backport success | `ymir_backported` | Active |
| `completed_reproducer_list` | Output | Reproducer success/failure (non-retry) | `ymir_reproducer_*` | Active |

**Sustaining bucket.** Deployments running with `SUSTAINING=true` (the
sustaining Jotnar pool) use a parallel family of the input queues —
`triage_queue_sustaining`, `{rebase,backport,rebuild}_queue_{c9s,c10s}_sustaining`
and their `_todo` priority twins, plus the `triage_queue_delayed_sustaining`
ZSET for delayed retries — with the same triggers, labels and transitions. The bucket is a property of the deployment and of the queue the
task came from, not of the issue: the fetcher routes sustaining issues into
these lists, the sustaining agents consume them, and retries replay onto the
source queue.

## Deduplication Logic

**Trigger labels are consumed by the fetcher, all other labels by the agent.** The fetcher atomically removes `ymir_todo` and `ymir_retry_needed` before pushing to Redis, replacing them with `ymir_triage_in_progress` so the very next sweep sees the in-progress marker and skips. The triage agent cleans up old `ymir_*` labels when it pops the task, preserving `ymir_rebase_waiting_for_siblings` until the sibling coordination completes. If the fetcher's atomic flip fails after retries, the Redis push is **skipped** — the issue stays eligible for the next sweep with its trigger label intact, rather than being enqueued without a dedup anchor.

```mermaid
flowchart TD
    START[Jira Issue Fetcher<br/>Found issue]
    INPROG{Has any<br/>ymir_*_in_progress?}
    TODO{Has ymir_todo?<br/>added by a member of<br/>Red Hat Employee group}
    RETRY{Has<br/>ymir_retry_needed?}
    OTHER{Has any other<br/>ymir_* label?}

    START --> INPROG
    INPROG -->|Yes| SKIP_RUN[Skip — already running]
    INPROG -->|No| TODO
    TODO -->|Yes| FLIP_TODO[Atomic flip:<br/>+ymir_triage_in_progress<br/>-ymir_todo]
    TODO -->|No| RETRY
    RETRY -->|Yes| FLIP_RETRY[Atomic flip:<br/>+ymir_triage_in_progress<br/>-ymir_retry_needed]
    RETRY -->|No| OTHER
    OTHER -->|Yes| SKIP_DONE[Skip — already processed]
    OTHER -->|No| PUSH_FRESH[Push to triage_queue<br/>user_triggered=False]

    FLIP_TODO --> PUSH_USER[Push to triage_queue<br/>user_triggered=True]
    FLIP_RETRY --> PUSH_RETRY[Push to triage_queue<br/>user_triggered=False]

    style PUSH_FRESH fill:#c8e6c9
    style PUSH_USER fill:#c8e6c9
    style PUSH_RETRY fill:#c8e6c9
    style SKIP_RUN fill:#ffcdd2
    style SKIP_DONE fill:#ffcdd2
```

## Run Behaviour by Trigger and Flag

Two env-var flags affect pipeline behaviour: `DRY_RUN` and `JIRA_ALLOW_STATUS_CHANGES`. Verbosity is no longer controlled by an env var — the system is quiet by default. Adding `ymir_todo` (which flows through the task as `user_triggered=True`) opts into acknowledgement and normal result comments. Error comments are always posted regardless of trigger: workflow error resolutions are treated as no-MR results (posted immediately), and crash-based errors are posted once after the final retry.

Important/Critical Y-stream CVEs may take the deterministic inheritance fast
path before the normal backport agent. A restricted LLM adapts only the target
spec; inherited patches remain exact shipped Git blobs and deterministic checks
audit the resulting files and protected spec metadata. This does not introduce
new Jira or GitLab labels: a validated inherited MR is still `ymir_backport`, reaches
`ymir_backported`, and enters the same consolidation queue. Pre-push failures
fall back without changing routing state. Detection of an already-inherited fix
is treated as a terminal error so a routing defect cannot manufacture an empty
success or consume queue retries. After a validated inherited commit reaches the
fork, retry metadata resumes MR publication without rerunning either backport
path. An immutable patch application failure records a task-level disable marker
so clone or queue retries continue only through normal backporting.

Ground rules:

- **Default is quiet.** Normal result comments are suppressed on automatic runs, and intermediate `_failed` labels are not written. Only `not-affected`, `postponed`, `open-ended-analysis`, and `clarification-needed` triage resolutions still post a comment unbidden (those have no MR to look at, so the comment is the only visible explanation), plus `backport`, `rebase` and `rebuild` for packages with the reproducer enabled, so a later `ymir_todo_reproducer` can read the triage result back even when the fix opened no MR. Error comments are posted once when processing stops via `post_terminal_error_comment()`, regardless of trigger. Policy read failures propagate and trigger agent-level retry; branch existence checks that fail are retried post-applicability.
- **`auto_processing.mode: triage_only`** (per package, in `ymir.yaml`) stops a run after triage: no rebase/backport/rebuild task is queued, and the resolution is recorded with `ymir_triaged_deferred_*`. Because triage is the deliverable, the result comment is always posted, including the instruction to add `ymir_todo` to run the fix pipeline. The reproducer is still enqueued. A run triggered by `ymir_todo` ignores this mode and executes the full pipeline, while `ymir_todo_triage` forces triage-only for that issue regardless of the package config. The per-issue choice is persisted as `ymir_triage_only`, which the agent and the postponement sweeps read so that an automatic re-entry keeps it in effect; the marker is cleared when a `ymir_todo` run is consumed.
- **`user_triggered=True`** (set on the task when the issue carried `ymir_todo` or `ymir_todo_triage`) enables an immediate private ack comment, normal result comments, and `_failed` labels. Error comments do not depend on this flag — they are posted once after retries are exhausted.
- **Labels that are state, not notification, are always written.** `ymir_triage_in_progress` at the start of triage, terminal `ymir_*_errored` / `ymir_triaged_*` at the end. Suppressing them would break dedup against the next fetcher sweep.
- **Jira workflow status changes are opt-in via `JIRA_ALLOW_STATUS_CHANGES`.** When the env var is unset or `false` (the default), the rebase/backport agents do NOT move the issue to "In Progress" on task pop, and the issue-verification agent does NOT transition issues to "Release Pending" / "Closed". When set to `true`, all of those transitions happen. The same flag also gates the preliminary-testing agent setting **`Preliminary Testing = Pass`** — that field admits the build into the next compose, triggers erratum creation, and moves the issue to Integration. Triage and the fetcher never touch the workflow status, regardless of the flag.
- **`DRY_RUN` is read by both fetcher and agent.** On the fetcher, `DRY_RUN=true` skips the atomic Jira label flip (`ymir_todo` / `ymir_todo_triage` / `ymir_retry_needed` are NOT consumed; `ymir_triage_in_progress` is NOT stamped) but the task is still pushed to Redis with the correct `user_triggered` value, so the agent — also presumably in `DRY_RUN` — can exercise its full dry-mode flow. `ymir_todo_reproducer` is not removed either. Implication: the trigger label stays on the issue, so every subsequent fetcher sweep re-picks the same issue (for `ymir_todo_reproducer`, once its 20-minute lock expires). That is fine in a test environment; never run a production cron with `DRY_RUN=true`. `DRY_RUN=true` also implies status changes are skipped, independent of `JIRA_ALLOW_STATUS_CHANGES`.

What happens for each trigger state:

| Trigger state at sweep time | Default behaviour | `DRY_RUN=true` |
|---|---|---|
| **No `ymir_*` labels** (fresh issue) | Fetcher pushes to `triage_queue`. Agent stamps `ymir_triage_in_progress`, runs triage, writes a terminal `ymir_*` label. Result comment is suppressed unless the resolution is `not-affected`, `postponed`, `open-ended-analysis`, or `clarification-needed` (or a fix resolution for a package with the reproducer enabled); error comments are posted once after the final retry. If the run auto-chains to rebase or backport, the downstream agent moves the Jira workflow status to "In Progress" when it pops the task — **only if `JIRA_ALLOW_STATUS_CHANGES=true`**; otherwise the status is left untouched. | Agent runs triage but `set_jira_labels` / `add_jira_comment` short-circuit on `DRY_RUN`. No labels, no comment, no MR, no workflow status change. Issue untouched in Jira. |
| **`ymir_todo`** (added by a member of `Red Hat Employee`, no `_in_progress`) | Fetcher verifies the latest `ymir_todo` add in the issue's changelog was performed by a Red Hat Employee; if so, atomically flips `ymir_todo` → `ymir_triage_in_progress` and pushes with `user_triggered=True`. Agent posts a private ack comment and a result comment on completion. `_failed` labels are written normally. Workflow status change is the same as the fresh-issue path (set by rebase/backport on auto-chain, gated on `JIRA_ALLOW_STATUS_CHANGES`). | Fetcher still verifies the author and skips the atomic flip (`ymir_todo` stays on the issue), but still pushes to Redis with `user_triggered=True`. Agent runs in dry mode and writes nothing; workflow status not changed. **Subsequent fetcher sweeps will re-push the same issue** because the trigger label was never consumed. |
| **`ymir_todo_triage`** (added by a member of `Red Hat Employee`, no `_in_progress`) | Fetcher verifies the latest `ymir_todo_triage` add the same way as `ymir_todo`, atomically flips it → `ymir_triage_in_progress`, stamps `ymir_triage_only`, and pushes with `user_triggered=True` and `triage_only=True`. The agent runs triage, then records `ymir_triaged_deferred_*` instead of queueing a fix; comments behave as in the triage-only mode above. If an authorized `ymir_todo` is also present, it wins (full pipeline), both trigger labels are consumed, and the marker is not stamped; an unauthorized `ymir_todo` is removed and this triage-only run proceeds. | Fetcher still verifies the author and skips the atomic flip (`ymir_todo_triage` stays on the issue), but still pushes the triage-only task. Agent runs in dry mode and writes nothing. Subsequent fetcher sweeps re-push the same issue. |
| **`ymir_retry_needed`** (no `_in_progress`) | Fetcher atomically flips `ymir_retry_needed` → `ymir_triage_in_progress`, pushes with `user_triggered=False`. If `ymir_triage_only` is present, the retry inherits `triage_only=True`. Agent runs full triage; behaves exactly like a fresh-issue run (no ack comment, result comment only for the four no-MR resolutions, plus fix resolutions for packages with the reproducer enabled; error comments posted once after the final retry). Workflow status change is the same as the fresh-issue path (gated on `JIRA_ALLOW_STATUS_CHANGES`). | Fetcher skips the atomic flip (`ymir_retry_needed` stays on the issue) but still pushes to Redis with `user_triggered=False`. Agent runs in dry mode and writes nothing; workflow status not changed. Subsequent fetcher sweeps will re-push the same issue. |
| **`ymir_todo`**, **`ymir_todo_triage`** or **`ymir_retry_needed`** **+** any `ymir_*_in_progress` label | Fetcher skips. Not enqueued. Workflow status not affected. | Fetcher skips. Not enqueued. Workflow status not affected. |
| **Any other terminal `ymir_*` label** (e.g. `ymir_triaged_rebase`, `ymir_triaged_deferred_rebase`, `ymir_rebased`, `ymir_triage_errored`) | Fetcher skips. Re-run by adding `ymir_todo` (recommended — produces an ack + result comment) or `ymir_retry_needed`. Workflow status not affected. | Fetcher skips. Workflow status not affected. |

JQL no longer restricts `ymir_todo` / `ymir_todo_triage` by assignee — the fetcher instead verifies per-issue that the user who added the label belongs to the `Red Hat Employee` Jira group by walking the issue's changelog. Each present trigger label is verified independently: one added by an external collaborator is removed on its own, and the fetcher skips the issue only when no authorized trigger remains. If the author lookup fails transiently, the fetcher skips the issue for that sweep and changes no labels.

---

**Last Updated:** 2026-12-10

Transient triage failures are scheduled in the deployment's delayed ZSET
(`triage_queue_delayed`, or `triage_queue_delayed_sustaining` in the sustaining
bucket) after the issue lock is released. Brew and Jira verification retries wait 60 seconds per attempt;
failed in-progress label writes wait 60 seconds. Queue polling promotes due tasks
atomically, retaining their attempt count and user-triggered priority, so backoff
leaves worker slots free for other issues.

Queue-depth throttling counts the deployment's `triage_queue`,
`triage_queue_todo`, and delayed ZSET (`triage_queue_delayed` or
`triage_queue_delayed_sustaining`). Delayed retries therefore reserve backlog capacity
before promotion and cannot cause the configured threshold to be exceeded by a
full delayed batch. The three depths are read in one Redis Lua invocation so a
concurrent delayed-task promotion cannot be omitted between separate reads.

Stale `ymir_triage_in_progress` recovery checks only normal, priority, and
delayed triage tasks. Reproducer retries are tracked separately and cannot
suppress recovery of a missing triage task for the same issue. Normal, priority,
and delayed triage payloads are read in one Lua snapshot, so delayed promotion
cannot make a task disappear between separate list and ZSET reads.
