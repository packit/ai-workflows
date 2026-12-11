# MR Consolidation Agent — Architecture and Design

## Problem Statement

When multiple CVE fixes or backports are filed for the same package and branch, each
backport agent run creates a separate merge request. Package maintainers then have to
manually combine these MRs, resolve spec file conflicts (Patch tag numbering, Release
bumps, `%prep` ordering), and adapt patches that touch overlapping source files so they
apply cleanly in sequence. This is tedious, error-prone, and blocks merge velocity.

The MR Consolidation Agent automates this: it picks up pairs of backport MRs, combines
their changes into a single coherent MR, verifies the result builds, and marks the
originals as consolidated.

## High-Level Architecture

```
┌──────────────┐       submit_merge_job()       ┌────────────────────┐
│              │  ─────────────────────────────▶ │                    │
│   Backport   │   (after filing an MR, if       │   Redis Queue      │
│   Agent      │    ymir.yaml enables it)        │   (Hash-based,     │
│              │                                 │    per pkg/branch) │
└──────────────┘                                 └────────┬───────────┘
                                                          │
┌──────────────┐       submit_merge_job()                 │
│   Rebuild    │  ─────────────────────────────▶          │
│   Agent      │   (after filing an MR, if                │
│              │    ymir.yaml enables it)                  │
└──────────────┘                                          │
                                                          │
┌──────────────┐       submit_merge_job()                 │
│ Jira Issue   │  ─────────────────────────────▶          │
│ Fetcher      │   (when ymir_consolidate_base            │
│              │    + _next labels match)                  │
└──────────────┘                                          │
                                                 pick_next_job()
                                                 (Lua-atomic)
                                                          │
                                                          ▼
                                                 ┌────────────────────┐
                                                 │  MR Consolidation  │
                                                 │  Agent (worker)    │
                                                 │                    │
                                                 │  1. list_open_mrs  │
                                                 │  2. fork & clone   │
                                                 │  3. filter by HEAD │
                                                 │  4. merge/append   │
                                                 │  5. build verify   │
                                                 │  6. log & commit   │
                                                 │  7. mark originals │
                                                 │  8. update Jira    │
                                                 │  9. requeue if >2  │
                                                 └────────────────────┘
```

## Redis Queue Design

### Data Structure

A single Redis **Hash** (`merge_consolidation_queue`) stores all consolidation jobs
and their leases. Each package-branch pair uses these fields:

| Field pattern              | Meaning                                     |
|----------------------------|---------------------------------------------|
| `{pkg}:{branch}:pending`  | A job waiting to be picked up               |
| `{pkg}:{branch}:active`   | A job currently being processed by a worker |
| `{pkg}:{branch}:recovery` | A cancelled or expired job waiting to retry |
| `{pkg}:{branch}:heartbeat` | Unix timestamp of the active worker's last lease refresh |

**Invariant**: At most one `active` and one `recovery` entry exist per
package-branch pair. A `pending` entry may coexist with `recovery` for an
automatic submission, but strict, label-triggered submissions reject existing
active or recovery work.

### Operations

**`submit_merge_job(package, branch)`** — Called by the backport agent after successfully
filing an MR. Creates a `pending` entry. If one already exists, it's a no-op (the
existing pending job will pick up the new MR when it runs).

This includes MRs produced by the Y-stream inheritance fast path. They retain
the normal `ymir_backport` label and contain one target Jira fix, so discovery,
ordering, stale-HEAD filtering, and per-commit consolidation need no special
case. Inheritance provenance (source Jira key, Brew NVR, and commit SHA) remains
in the original MR description.

Each new consolidated MR includes a link to its own execution trace before
the shared footer. Source MR descriptions are collapsed by default and retain
their trace links. When a source is an earlier consolidation, its description
and child MRs stay nested inside that dropdown. The current run's link does
not depend on Jira keys in commit footers; it is omitted when tracing or
`TRACE_VIEWER_URL` is unavailable. Existing issue-overview links in source MRs
are preserved.

**`pick_next_job()`** — Prioritizes `recovery` over `pending`, then atomically
deletes the selected field and creates the canonical `active` field. The same
Lua script also initializes the heartbeat. Multiple concurrent workers cannot
pick the same job.

**`refresh_active_heartbeat(package, branch, payload)`** — Atomically refreshes
the heartbeat only while the active payload still matches the worker's payload.
The worker aborts if ownership is lost or Redis remains unavailable long enough
for the lease to expire.

**`complete_job(package, branch, payload)`** — Atomically deletes the active
payload and heartbeat only when the payload still belongs to that worker.

**Cancellation and stale recovery** — A cancelled worker atomically moves its
matching active payload to `recovery`. The poller also moves active jobs whose
heartbeat has expired to `recovery`, using a compare-and-move operation. This
preserves work across planned redeployments and hard crashes without allowing
an older worker to delete or requeue a replacement worker's job.

### Why a Hash Instead of a List/Stream?

- **Deduplication**: The key structure naturally prevents duplicate jobs for the same
  package-branch pair.
- **At-most-one-active guarantee**: A worker checks for an existing `active` key
  before promoting, all within a single Lua script.
- **Visibility**: `HGETALL` gives a full snapshot of all in-flight work.
- **Crash recovery**: Heartbeat expiry and cancellation move jobs to durable
  recovery storage rather than relying on a list requeue.

## Workflow Steps

### Step 1: `list_open_mrs`

Queries the GitLab API for open MRs on the target project/branch with the
`ymir_backport` label, sorted by creation date (oldest first). MRs already labeled
`ymir_consolidated` are excluded. If fewer than 2 eligible MRs remain, the workflow
exits with a no-op success status.

If branch info is pre-populated (e.g., in tests or direct invocation with
`backport_branches`), this step is skipped entirely.

### Step 2: `fork_and_prepare_dist_git`

Forks the upstream dist-git repository (or reuses an existing fork), clones it locally,
and checks out the target branch. Then fetches all candidate MR branches into the local
clone.

#### Stale MR Filtering

After fetching branches, the workflow resolves the current HEAD of the target branch
and runs `git merge-base <target_branch> <mr_branch>` for each candidate MR. If the
merge-base does not equal the target branch HEAD, the MR is **stale** — it was created
against an older version of the branch. Stale MRs are logged with a warning and
excluded from consolidation.

This prevents merging MRs that are out of date. Responsibility for rebasing a stale
backport onto the current HEAD remains with the backport agent (or a manual rebase).

Only the two oldest non-stale MRs are selected for consolidation.

### Step 3: `run_consolidation_agent`

An LLM agent (BeeAI `ReasoningAgent`) is given the local clone, both source branches,
and detailed instructions for combining the changes. The agent:

1. **Examines** both branches to understand the changes (spec file diffs, new patch
   files, overlapping source files).
2. **Orders patches by size** — the physically larger patch gets a lower Patch number
   so it is applied first. This minimizes the adaptation work needed for the smaller
   patch.
3. **Adapts overlapping patches** — if two patches modify the same source files, the
   later patch's context lines must be updated to match the post-first-patch source.
   The agent uses `run_package_prep` to produce the intermediate source tree and
   regenerates or fixes the later patch accordingly.
4. **Verifies** all patches apply without fuzz warnings and builds an SRPM.

If the agent reports failure, the workflow transitions to `handle_failure`.

### Step 4: `run_build_agent`

The shared `BuildWorkflow` submits the prepared SRPM to Copr deterministically,
using an LLM only to diagnose failed builds with logs. The Copr project name is
the first Jira key collected from commit footers, or
`consolidation-{package}-{branch}` when there are no Jira footers. Unsupported
characters are replaced and generated names are limited to 100 characters, with
a hash suffix when changed to distinguish packages and branches. The fallback
stays stable across retries and does not populate Jira metadata or commit footers.

With Konflux, the workflow pushes a candidate commit to a temporary fork branch
and builds its revision. It deletes that branch when the build finishes.

On failure, the workflow retries the selected consolidation flow with the build
error, up to `max_build_attempts` times (default 3). Consolidation requires a
successful build; timeouts do not permit publication.

### Step 5: `stage_changes`

Stages all modified files (`git add -A`) in the local clone.

### Step 6: `run_log_agent`

An LLM agent generates the changelog entry and commit message for the consolidated
changeset, summarizing all merged branches and resolved Jira issues.

### Step 7: `commit_push_and_open_mr`

Squashes all commits into a single commit with the generated log message, pushes to
the fork, and opens a new consolidated MR against the target branch. The consolidated
MR is labeled `ymir_backport` so it can be discovered by subsequent consolidation runs.

In dry-run mode, this final publication step skips the push and MR creation.
With the Konflux backend, `run_build_agent` pushes a temporary scratch branch
to the fork, including in dry-run mode, and deletes it after the build. The
live consolidated MR branch is pushed only by the final publication step.

### Step 8: `mark_original_mrs`

Labels the two original MRs with `ymir_consolidated` so they are excluded from future
consolidation runs. The MRs remain **open** — they are not closed — so maintainers can
still review and reference them. In dry-run mode, this is logged but not executed.

### Step 9: `update_jira_issues`

Posts a comment on every Jira issue involved in the consolidation, linking the new
consolidated MR. Without this, a maintainer would have no pointer from the Jira issue
to the consolidated replacement. In dry-run mode, this is logged but not executed.

### Step 10: `requeue_if_needed`

If more than 2 non-stale MRs were found in step 2, the workflow submits a new
consolidation job to the Redis queue. The next run will find the newly created
consolidated MR (labeled `ymir_backport`) plus the remaining originals — it excludes
any MR already labeled `ymir_consolidated` — and merges the next pair.

This creates a chain: 4 MRs → consolidate 2 → requeue → consolidate result + 3rd →
requeue → consolidate result + 4th → done. Each step reduces the count by one until
all MRs are folded into a single comprehensive MR.

**No infinite loop risk**: The requeue count is based on the number of non-stale MRs
found after HEAD-filtering. Each successful consolidation marks 2 MRs as
`ymir_consolidated` (excluding them from future searches) and creates 1 new MR,
reducing the eligible count by 1. The workflow only requeues when `count - 2 >= 1`,
i.e., when 3+ MRs were present.

## Leftover MR Cleanup

Source MRs, including intermediate consolidated MRs produced by chained
consolidation runs, remain open for review and reference after consolidation.
The `mr-cleanup` job (`openshift/cronjob-mr-cleanup.yml`) is scheduled daily
at 04:00 UTC. It closes an open MR from a configured bot account when its
commit messages contain at least one `RHEL-*` key on a `Resolves:` line and
all matching issues are `Closed` in Jira. MRs without matching Jira
references are skipped. Cleanup runs independently of when the consolidated MR
is merged.

The consolidation agent adds the cleanup notice before the shared MR footer.

## Per-Package Configuration

Consolidation is enabled by default for all packages. The backport agent reads
`ymir.yaml` from the per-package rules repository
(`gitlab.com/redhat/centos-stream/rules/<package>/ymir.yaml`) before
submitting a consolidation job.

```yaml
consolidation:
  merge_mrs: true
  release_strategy: per_commit
```

| Field              | Default          | Description                                             |
|--------------------|------------------|---------------------------------------------------------|
| `merge_mrs`        | `true`           | Enable/disable MR consolidation for this package        |
| `release_strategy` | `"per_commit"`   | `"per_commit"`: separate commit per original MR, each bumping Release by 1 (base→base+1, base+1→base+2). `"merged"`: single Release bump (+1 from base, all patches in one commit) |

If the file is absent or unreadable, consolidation runs with defaults (enabled, `per_commit` strategy).

## Running the Agent

### Standalone (direct mode)

For manual testing against a real package:

```bash
make run-mr-consolidation-agent-standalone \
    PACKAGE=expat \
    BRANCH=rhel-9.8.0 \
    DRY_RUN=true
```

In direct mode, the agent queries GitLab for open MRs on the specified package/branch,
runs the consolidation workflow once, and exits. No Redis connection is used, so the
requeue step logs a warning but does not submit follow-up jobs.

### Queue mode (production)

When started without `PACKAGE`/`BRANCH` env vars, the agent enters a polling loop on
the Redis queue, picking up jobs submitted by backport agents.

### E2E tests

```bash
make run-mr-consolidation-agent-e2e-tests DRY_RUN=true
```

The E2E test suite runs backport agents (or replays cached backport patches) to create
backport branches in a mock bare repository, then runs the consolidation workflow
against them, and verifies:

- Both patches are present in the consolidated changeset
- The spec file has correct Patch tags and `%prep` lines
- An SRPM builds successfully
- An LLM-as-a-judge evaluation confirms the consolidated patches still fix the
  original CVEs

## Triggering Modes

### Auto mode (backport-triggered)

After filing a backport MR, the backport agent calls `submit_merge_job(package,
branch)`. The consolidation worker picks up the job, queries GitLab for all open
backport MRs on that package/branch, and consolidates the two oldest non-stale ones.

### Label-triggered mode

Maintainers can request consolidation of two **specific** MRs by adding Jira labels:

1. Add `ymir_consolidate_base` to the Jira issue whose MR should be the base.
2. Add `ymir_consolidate_next` to another issue (same package/branch) whose MR should
   be merged on top.

The `JiraIssueFetcher` periodic scan detects the pair, matches them by component and
`fixVersions`-derived branch, and calls `submit_merge_job(package, branch,
source_issues=[base_key, next_key])`. It then removes both labels and posts a comment
on each issue confirming submission.

When the consolidation worker picks up a job with `source_issues` set, it resolves
each Jira key to its GitLab MR (by searching MR titles/descriptions) and consolidates
exactly those two MRs — it does **not** fall back to the "oldest two" heuristic.

**Unmatched labels**: If a `ymir_consolidate_base` issue has no corresponding
`ymir_consolidate_next` for the same package/branch (or vice versa), the fetcher logs
a warning and leaves the labels untouched for the next sweep.

## Rebuild + Backport Consolidation

When a package has both an open backport MR (`ymir_backport`) and a rebuild MR
(`ymir_rebuild`) for the same branch, the consolidation agent can fold the rebuild
into the backport. This avoids a double Release bump since the backport already
bumps Release.

### How it works

1. **Discovery**: `list_open_mrs` searches for both `ymir_backport` and `ymir_rebuild`
   labeled MRs. At least one backport MR must be present.
2. **Selection priority**: backport+backport pairs are consolidated first. Only when
   fewer than 2 backport MRs exist does the agent pick a backport+rebuild pair.
3. **Append-only flow**: The backport branch is cherry-picked as the base. The rebuild
   branch is NOT cherry-picked (its Release bump + changelog are redundant). Instead,
   only the rebuild's Jira ticket(s) and CVE(s) are appended to the commit message.
4. **CVE propagation**: CVE IDs from both MRs are collected. The `CVE:` line in the
   commit message is updated only if the base backport already had one (respecting
   per-package maintainer rules that may omit it).
5. **Output**: The consolidated MR is labeled `ymir_backport`. The original rebuild MR
   is labeled `ymir_consolidated`.

### Triggering

Both the backport agent and the rebuild agent submit consolidation jobs after
creating their MRs (when `ymir.yaml` enables consolidation). The consolidation
agent discovers eligible pairs regardless of which agent triggered the job.

## Rebuild MR Reuse (duplicate prevention)

The consolidation agent is an after-the-fact mechanism: it merges MRs that
already exist. To avoid creating duplicate rebuild MRs in the first place, the
rebuild agent reuses an already-open rebuild MR when one exists for the same
package and target branch:

1. **Discovery**: after forking and cloning, the `reuse_existing_mr` workflow
   step lists open `ymir_rebuild` MRs for the package/branch (oldest first,
   skipping MRs already labeled `ymir_consolidated`; all result pages are
   walked). Only MRs whose source project is the shared fork are eligible —
   the fork's numeric project ID is resolved once
   (`get_gitlab_project_id`) and compared against each MR's
   `source_project_id` (already present in the listing, so no per-MR
   requests are needed); a listing that cannot verify an MR's source
   project fails retriable instead of selecting or silently skipping an
   unverifiable MR.
2. **Branch reuse**: the existing MR's source branch is fetched from the
   shared fork and checked out, and its head is verified against the MR's
   recorded head SHA (a mismatch means the MR originates in a different
   fork, or the branch changed since the listing — retriable). The MR is
   then rewritten into a **single consolidated rebuild commit** — the branch
   is reset to the current dist-git branch tip, so the normal flow produces
   one release bump, one changelog entry, and one build covering the old and
   new issues together (the same end state triage-level consolidation
   produces), on top of the latest target state. The issues the old MR
   already resolves are parsed from its description (only keys explicitly
   marked as resolved — the browse-link section — are folded; dependency
   issues and free-text mentions are excluded) and carried as consolidated
   siblings, so the regenerated commit message, changelog entry, and MR
   description list all of them.
3. **Rewrite safety**: before rewriting, the step verifies that every commit
   on the MR branch was created by Ymir (the commit message carries the
   Ymir marker; maintainers are invited to push to the branch and a rewrite
   would discard their work). A branch with maintainer commits is left
   untouched and fails with a non-retriable `RebuildMrRewriteBlockedError`;
   a clarification-needed warning (MR URL, branch, and the reason) is posted
   to the Jira issue so a human decides how to include the new issue. The
   rewritten branch is pushed with `--force-with-lease` against the recorded
   remote head, so a remote update made after the verification is not
   silently lost.
4. **Description regeneration**: the MR description is regenerated from the
   single consolidated rebuild; the MR title is preserved.
5. **Serialization**: queue-mode processing takes a per-package/branch Redis
   lock (`lock:rebuild-package:<package>:<branch>`) around the workflow so two
   rebuild agents for the same package cannot race past the MR lookup and
   both open new MRs. The second run waits, then finds and extends the first
   run's MR. When the lock cannot be acquired (busy past the wait deadline
   or Redis unreachable), the task is requeued instead of proceeding
   unlocked.

If the existing MR is found but its branch cannot be fetched/checked out, or
its commits cannot be inspected, the rebuild fails with a
retriable `ExistingRebuildMrNotReusableError` — it never silently falls back
to opening a duplicate MR. Once retries are exhausted, a clarification-needed
warning (MR URL, branch, and the failure reason) is posted to the Jira issue
for manual resolution. Multiple open rebuild MRs (ambiguous choice) and
rewrite-blocked MRs (maintainer commits on the branch) fail
immediately with a non-retriable clarification warning.

Reruns of the *same* Jira issue go through the same verification and
rewrite (the branch is fetched, verified against the MR's head SHA, and
reset to the dist-git tip); the issues previously folded into the MR are
folded again, so they survive the rerun, and the rewritten branch is
pushed with the same lease protection.

## Safety Invariants

| Invariant | Mechanism |
|-----------|-----------|
| No duplicate jobs per package-branch | Redis Hash key structure + `submit_merge_job` checks |
| No concurrent processing of same package-branch | Lua script atomic promote in `pick_next_job` |
| No stale MR merging | `git merge-base` check against current target branch HEAD |
| No infinite requeue loop | Requeue only when `non_stale_count - 2 >= 1`; each consolidation reduces count by 1 |
| Build verification before MR creation | Build agent with retry loop, same pattern as backport agent |
| No re-consolidation of consumed MRs | Original MRs are labeled `ymir_consolidated` and filtered out of future searches |
| Dry-run publication limits | `DRY_RUN=true` skips the live branch push, final MR creation, MR labeling, and Jira comments; Konflux build validation still pushes and deletes a temporary candidate ref |
| Label pair atomicity | Fetcher removes both consolidation labels and posts comments only after successful job submission |
| Jira traceability | `update_jira_issues` posts consolidated MR URL to every involved Jira issue |

## File Map

| File | Purpose |
|------|---------|
| `ymir/agents/mr_consolidation_agent.py` | Workflow orchestration, state machine |
| `ymir/common/merge_queue.py` | Redis queue functions (`submit_merge_job`, `pick_next_job`, `complete_job`) |
| `ymir/agents/prompts/mr_consolidation/instructions.j2` | LLM agent instructions (patch ordering, adaptation, verification) |
| `ymir/agents/prompts/mr_consolidation/prompt.j2` | LLM agent prompt template (MR details, retry context) |
| `ymir/common/models.py` | Pydantic schemas (`MergeConsolidationJob`, `PackageConsolidationConfig`, I/O schemas) |
| `ymir/common/constants.py` | `MERGE_CONSOLIDATION_QUEUE` Redis key name |
| `ymir/tools/privileged/gitlab.py` | `ListProjectMergeRequestsTool`, `AddMergeRequestLabelsTool` |
| `ymir/agents/backport_agent.py` | `submit_consolidation_job` step (triggers consolidation) |
| `ymir/agents/rebuild_agent.py` | `submit_consolidation_job` step (triggers consolidation for rebuild+backport), `reuse_existing_mr` step (duplicate prevention) |
| `ymir/jira_issue_fetcher/jira_issue_fetcher.py` | Label-triggered consolidation scanning (`_process_consolidation_labels`) |
| `ymir/agents/tests/unit/test_mr_consolidation.py` | Unit tests for Redis queue logic |
| `ymir/agents/tests/e2e/mr_consolidation/` | E2E test suite with LLM judge evaluation |
