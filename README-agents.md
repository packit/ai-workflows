# Package Maintenance Workflows as AI agents

A set of AI agents interconnected via Redis and observed by Phoenix. Triage runs in Temporal. Triage and
its CVE applicability check use Pydantic AI. The other agents use BeeAI.
Every agent can run individually or pick up tasks from a Redis queue.

See [README.md](README.md) for general notes about setting up the development environment.

## Container init

Both agent images run catatonit as PID 1. It forwards signals to the agent and
reaps orphaned subprocesses after they exit. Agents remain persistent queue
workers for the Redis workflows. Temporal triage uses a worker pod per request.

CI runs `python3 scripts/check_agent_init.py` to verify that OpenShift agent
containers preserve the image entrypoint. This YAML check requires PyYAML.
After building both images, CI runs `python3 scripts/test_agent_init.py` to check
catatonit as PID 1, orphan reaping, signal forwarding, exit codes, non-root
execution, and agent module imports through the image entrypoint. Both scripts
can also run locally; add `--engine podman` to the runtime check to use Podman.

The API image runs an import and route setup check during its build. PR CI also
builds `Containerfile.api` and checks `/healthz` as the image's non-root user,
so missing Python dependencies fail before the image is published.

## Architecture

### Triage runtime

The triage agent, its submission client, and the Temporal controller and
execution worker live in [ymir.agents.triage](ymir/agents/triage/).

Triage runs its eligibility, analysis, applicability, policy and Jira steps in
Python. Pydantic AI runs the two model conversations and returns validated
results. The workflow includes the main Jira issue in the prompt when prefetch
succeeds. The triage agent can use `get_jira_details` to read the main issue or
look up other trackers during analysis.
The existing MCP session, tool schemas, local mock repository options,
Jira labels, queue payloads and downstream build integrations are shared with
the rest of Ymir. The rebuild workflow continues to use its BeeAI applicability
agent with the same prompt and tools.

`CHAT_MODEL_TRIAGE` overrides `CHAT_MODEL` in the triage worker and standalone
mode. The Vertex Claude and Gemini routes use the existing Google project,
location and application credentials. Triage also accepts the `anthropic:`,
`gemini:` and `openai:` routes. `BEEAI_MAX_ITERATIONS` supplies the Pydantic AI
model request limit and `BEEAI_MAX_RETRIES_PER_STEP` supplies its tool and output
retry limits. The custom BeeAI context compaction and tool loop checker apply
to BeeAI agents. Triage uses Pydantic AI's request limit and retry handling.

Phoenix receives Pydantic AI OpenTelemetry spans through the existing collector.
The triage E2E report reads usage from the Pydantic AI result.

The packaging workflows use these agents:
- **Triage Agent**: Analyzes JIRA issues and determines resolution path. It uses title, description, fields, and comments to find out root cause of the issue. It can ask for clarification, create tasks for other agents or may take no action if not needed.
- **Rebase Agent**: Updates packages to newer upstream versions. A Rebase is only to be chosen when the issue explicitly instructs you to "rebase" or "update". It looks for upstream references that are linked, attached and present in the description or comments in the issue.
- **Backport Agent**: Applies specific fixes/patches to packages. It looks for patches that are linked, attached and present in the description or comments in the issue. It tries to apply the patch and resolve any conflicts that may arise during the backport process.
- **Issue Verification Agent**: Manages the post-fix lifecycle of a JIRA issue — from merged MR through errata creation, testing analysis, and status transitions to RELEASE_PENDING. Migrated from the supervisor's `IssueHandler`.

### CVE applicability confidence

The applicability agent reports **Confidence** (`high`, `medium` or `low`) with
an evidence-based reason. Triage retains this assessment in structured results,
traces and Jira comments, including when the conclusion becomes `not-affected`
or a buildroot check postpones a rebuild.

- **High:** direct target-source evidence supports the conclusion and the relevant
  build features or execution paths have been verified.
- **Medium:** evidence supports the conclusion, but an important inference or
  verification gap remains.
- **Low:** evidence is incomplete or conflicting.

If RPM prep fails, the agent must account for the missing downstream patches in
its confidence reason. The workflow preserves the model's rating without applying
a fixed cap. Skipped or failed applicability checks remain unassessed
(`null`); older results without a rating also remain unrated. Confidence is
informational: it is not a calibrated probability, CVE severity or permission to
close an issue, and it does not change resolution or queue routing.

Triage also maintains one of `ymir_applicability_confidence_low`,
`ymir_applicability_confidence_medium` or `ymir_applicability_confidence_high`
on the Jira issue. A completed run replaces previous
confidence labels, or removes them if applicability remains unassessed. See the
[label reference](jira_label_workflow_routing.md#confidence-labels) for definitions.

### Z-stream branch consistency

Before creating a working branch, backport, rebase, rebuild, and MR consolidation
compare the target Z-stream branch with the latest Brew build source commit. If
the target branch does not contain that commit, the workflow continues and adds
a warning with the relevant commit IDs to the MR description. A build source
commit missing from the clone is also flagged for review. The check is skipped
for other branches; Brew lookup failures and unexpected Git errors are logged
without claiming the branch is stale.

### Branch creation blocked by dist-git policy

A new internal z-stream branch is based on the newest build visible in its
`-z-pending` tag. Because Koji tag inheritance can expose a build from an older
stream, that base commit may reference fixes targeted at the previous
Z-stream. The dist-git `gitbzverify` hook then declines the push. Ymir detects
this specific rejection and posts a Jira wiki-markup comment naming the
rejected issues and fix versions, explaining why the base commit cannot be
used, and listing the ways to unblock: sync the branches, create the missing
branch from an accepted base, or retry with `ymir_todo`. The raw hook output
is kept in the logs and as a size-limited, credential-redacted copy in the
trace context rather than in the Jira comment. The failure is not retried: it
stops at the final failure step until a maintainer acts.

### Manual creation of internal z-stream branches

Packages can disable automatic branch creation in their rules repository's
`ymir.yaml` (`gitlab.com/redhat/centos-stream/rules/<package>`):

```yaml
branch_creation:
  automatic: false
```

Triage still analyzes applicability and chooses a resolution. If a rebase,
backport, or rebuild needs a missing internal z-stream branch, processing waits
with `ymir_manual_branch_needed`. This also applies to direct triage runs.
Consolidated rebase and rebuild siblings receive the same label, protecting the
whole group from abandoned-task recovery. Comments identify the primary issue:
create the branch manually, then add `ymir_todo` to that primary to resume.
Re-triage (triggered by adding `ymir_todo`) clears old hold labels as part of
its normal label cleanup. Rebase siblings and primaries still waiting for
sibling triage do not receive premature retrigger instructions.

Missing or empty configuration, or an omitted `branch_creation` section,
defaults to automatic creation. Failures reading the policy propagate to the
workflow and trigger agent-level Redis retry; after retries are exhausted the
issue receives an errored label. Branch existence checks that fail leave the
field unknown and are retried post-applicability. Existing branches can be used
regardless of this setting; CentOS Stream and modular branches keep their
existing handling. Dry runs do not write hold labels or comments.

### Triage-only auto-processing

Packages that cannot consume CI capacity for the full fix pipeline can stop
Ymir after triage. The mode is set per package in the same `ymir.yaml`:

```yaml
auto_processing:
  mode: triage_only
```

Triage still analyzes the CVE, checks applicability, and enqueues the
reproducer, so the issue is ready for a developer. Instead of queueing the
rebase/backport/rebuild agent and opening an MR, triage records the decision
with a terminal `ymir_triaged_deferred_backport`, `ymir_triaged_deferred_rebase`,
or `ymir_triaged_deferred_rebuild` label and posts a comment explaining the
result. These labels are not in-flight states, so the fetcher never treats them
as stale work.

To run the fix pipeline later, a maintainer adds `ymir_todo`. A `ymir_todo`
run ignores `triage_only` and always proceeds with the full pipeline, exactly
as it does for a package without the setting. Because the deferred label is
terminal rather than in-flight, the issue does not block
Z-stream dependency checks or sibling consolidation.

Triage-only can also be requested per issue, for packages that run the full
pipeline by default: adding `ymir_todo_triage` (Red Hat Employee only, verified
per issue like `ymir_todo`) runs triage and defers the fix. If both labels are
present, `ymir_todo` wins and the run executes the full pipeline; both trigger
labels are consumed.

The per-issue choice is persisted as the `ymir_triage_only` label so it survives
automatic re-entry. When the fetcher consumes `ymir_todo_triage` it stamps the
marker, and the triage agent and the postponement sweeps read it on later runs,
so a postponed issue that the sweep re-queues (or a task recovered after a crash)
is triaged again without starting the fix pipeline. The marker is cleared when
the fetcher consumes `ymir_todo`, the explicit request for full processing.

Missing or omitted `auto_processing` configuration defaults to `mode: full`.
Malformed YAML, an unknown mode, or a wrongly shaped section is logged and also
defaults to full so a broken rules file cannot silently disable the fix
pipeline. Fetch failures propagate and trigger the normal agent-level retry.

### Y-stream inheritance fast path

For Important and Critical Y-stream CVEs, triage carries the shipped leading
Z-stream clone build to the backport agent. The leading stream is the entry in
`current_z_streams`; `upcoming_z_streams` is not an inheritance source. The agent
uses only the leading source for the target Y-stream's RHEL major; it does not
fall back through older Z-streams. Before invoking the normal LLM backport, the
agent may reproduce the exact single-issue Z-stream packaging commit on
`cXs` when the Brew build and target spec have the same Epoch:Version. The commit
source, Jira footer, and changed files are validated deterministically. An
inheritance-only LLM maps the source spec change onto the Y-stream spec, but
inherited patch files must remain byte-for-byte identical to their shipped
Z-stream Git blobs. The LLM cannot use shell, network, file-creation, or
patch-generation tools, and its spec changes are audited before release and
changelog bookkeeping is added.

### Cross-stream MR titles

In Redis queue mode, rebase, backport, and rebuild workflows fetch the current Jira
summary before modifying the changelog. For CVEs, a valid `CVE-YYYY-NNNN`
identifier makes that ProdSec-formatted summary the canonical title. For non-CVE
issues, the summary is only context and an invalidation input: on a cache miss, a
Title Agent generates a title from the implemented change. A stable Redis key
scoped to the package and issue family atomically elects one generated title for
all sibling workers. CVE families are identified by their normalized CVE set;
non-CVE siblings are identified by the root issue of their Jira Cloners chain,
falling back to the current issue key when that relationship cannot be resolved.
For a normal backport from exactly one RHEL GitLab dist-git commit, the source
commit subject is used as `source_title` for the commit and MR instead. Its
source changelog entry remains the changelog source. Multiple source commits do
not select a title and retain the existing combined source-changelog behavior.
When no direct source title is available, backports inspect resolved sibling
issues for the same CVE or Jira Cloners family and package. The newest sibling
by Jira resolution date supplies a durable source title and changelog from its
RHEL or CentOS Stream dist-git source commit. Y-stream backports retain their
shipped Z-stream candidate path, which selects the newest validated Brew build
by build ID and commit SHA before this general fallback.
Consolidated tasks use a canonical record only when every included issue belongs
to that same family; mixed-family consolidations generate an aggregate title
without caching it under an individual family.
The record requires the Jira issue that supplied its title, a summary digest, and
the Jira `updated` timestamp. Only a newer, UTC-normalized timestamp from that
source issue may atomically replace the family record; sibling issue updates
reuse the elected title. Invalid cache values are compare-and-deleted so they
cannot remove a concurrently published title. Canonical records expire after
30 days.

For normal workflows, the Log Agent receives an RPM-escaped form of the canonical
title before adding an explicit changelog entry. The workflow then verifies and
corrects that new entry deterministically. The inherited backport path writes the
same escaped title directly and adds a separate historical-style `Resolves:` line.
Commit and MR subjects retain the original title. `%autochangelog` specs continue
to derive the title from the commit and receive no explicit entry. Direct and
dry-run workflows do not read or write canonical title records. Malformed
Jira/cache metadata or a title-agent result that is blank, multi-line, over 80
characters, or contains a recognized Jira key falls back to ordinary Log Agent
title generation.
Rebuild workflows also fall back when a canonical title omits an updated
dependency component, so rebuild titles always identify their dependencies.
Malformed Jira `updated` timestamps similarly fall back without being cached.
The Title Agent treats Jira summaries, implemented-change context, and source
changelog text as untrusted data, never as instructions.

The inherited change must pass clean `%prep`, SRPM creation, and Copr validation.
If an immutable patch is changed or does not apply cleanly, inheritance is
disabled durably and the existing normal backport starts with the original patch
URLs. Any other pre-push source failure also resets the checkout and starts the
normal backport; only an environmental cleanup failure permits one fresh-clone
retry of the same leading source. An already-present fix is a routing error, not
a successful no-op. After a push, recovery never creates a second fallback
backport. The publication checkpoint is created only after build validation
succeeds and is cleared if inheritance is abandoned. The queue task stores it,
and a retry verifies that the fork branch still points at the validated commit
before it resumes at MR creation. Routing-invariant failures are terminal and
are not requeued.


### Build validation

Backport (including Y-stream inheritance), rebase, MR updates, and MR
consolidation use a shared `BuildWorkflow`. Its `execute_build` step calls
`build_package` through the existing MCP gateway. `BUILD_BACKEND=copr` submits
and polls Copr; `BUILD_BACKEND=konflux` builds the pushed fork commit
as a scratch Konflux PipelineRun. Modular packages are the exception: they
always build with Copr, even when `BUILD_BACKEND=konflux`, because Konflux
cannot enable a module stream. Branches whose RHEL major is listed in the
agents' `COPR_RHEL_MAJORS` (default `8`, so RHEL 8 builds use Copr) also build
with Copr. The gateway then also exposes Copr as
`build_package_copr`. The discovered spec filename is passed to
Konflux when it differs from the package name. The generated SRPM determines
which single architecture Konflux validates, preferring x86_64 when supported. See
[Konflux backend](docs/konflux-backend.md) for configuration and
[the threat model](THREAT_MODEL.md) for its external
dependencies. Shared `run_tool()` validates the response as a `BuildResult`
using its opt-in `expected_output` schema; other callers' raw results are unchanged.
Successful validation makes no build-stage LLM calls. Timeouts, tool errors,
and failures without log artifacts are returned directly to the workflow.

For a failed build with log artifacts, the workflow runs `diagnose_failure`,
where `BuildFailureAnalyst` explains the existing failure. It cannot invoke
`build_package` or change the outcome flags; workflow code owns success, timeout,
and infrastructure-error classification.
Gateway-based diagnosis requires both `download_artifacts` and
`extract_log_snippets`. If either is missing, the analyst retrieves and inspects
the log URLs in its local sandbox instead.
If diagnosis fails, the original build error is retained. Callers keep their
existing retry and timeout policies: ordinary backport/rebase/MR-update paths
may proceed after a timeout, while inheritance and consolidation require success.

Consolidations without Jira footers derive their Copr project name from
`consolidation-{package}-{branch}`, replacing unsupported characters and limiting
the name to 100 characters. Changed names include a hash suffix to distinguish
packages and branches across sanitization or truncation. This fallback is stable
across retries and is not added to Jira metadata or commit footers.

Standalone rebuild does not have this Copr validation stage. Dry-run mode still
performs real build validation; it does not turn a build into a success without
running it.

Incremental backport repairs keep `fix-attempts.md` and archived build logs in
`<local_clone>-build-logs`, beside the dist-git and upstream checkouts. This
preserves diagnostic history between repair attempts without allowing Git
staging in either checkout to include those files in generated patches. The
repair prompt provides the file path for reading previous attempts and
appending the outcome. The directory is removed with the issue's working
directory on a fresh run.

A repair response that reports failure is recorded there and retried without
another build, up to `MAX_INCREMENTAL_FIX_ATTEMPTS` (default:
`MAX_BUILD_ATTEMPTS`). A successful repair candidate goes through the build
step for validation. The workflow reports failure when either budget is
exhausted.

Backport context management is initially disabled. Set
`BACKPORT_CONTEXT_MANAGEMENT=true` to let the model compact older investigation
history during normal backports and incremental repairs. Task and system
instructions remain available, and every shared or package maintainer-rule
fetch is retained verbatim with its arguments and result. Models configured for
sequential tool calls compact in a standalone turn; parallel-capable models can
pair compaction with an independent useful operation. Incremental repairs still
use the on-disk `<local_clone>-build-logs/fix-attempts.md` history across fresh
repair-agent instances. Set the variable to `false` or leave it unset for the
original behavior.

Protected compaction retains every original user message verbatim and in order,
including earlier instructions in multi-message inputs. Generated context
summaries remain replaceable by later compactions.

On model requests, stored context summaries are delivered as paired synthetic
tool calls/results and explicitly marked as untrusted model-generated notes.
They cannot authorize changes or override tasks and maintainer rules. Protected
compaction removes standalone reasoning-only retry messages, preserving reasoning
attached to retained tool calls. Rejected compactions log a specific validation
reason; unexpected failures log their type and stack locations without task,
rule, or tool-result contents.

## Dry run mode

`DRY_RUN=true` suppresses Jira writes and merge request creation. Builds still run.
It does **not** make Git operations read-only: Konflux validation pushes a
temporary scratch branch to the fork and deletes it when the build finishes.
The live MR branch is pushed only after a successful build outside dry-run.
Copr validates its local SRPM without pushing a build candidate. Preparing a
checkout can also create a GitLab fork or a missing internal Z-stream branch.

For local testing, use `DRY_RUN=true` to avoid Jira and MR writes, and use mock
repositories and a disposable `FORK_NAMESPACE` when you need to avoid changes to
shared Git repositories. Check the target branch before running against real
internal dist-git.

## Jira status changes (opt-in)

By default, agents do NOT change the Jira workflow status of issues
(e.g. "New" → "In Progress" when the backport agent picks up a task,
or "Release Pending" / "Closed" when the issue-verification agent
finishes), and the preliminary-testing agent does NOT set the
`Preliminary Testing` field to `Pass`. The Pass field is gated by the
same flag because setting it admits the build into the next compose,
triggers erratum creation, and moves the issue to Integration — its
downstream effect is equivalent to a status transition. To enable all
of the above, set:

```bash
JIRA_ALLOW_STATUS_CHANGES=true
```

When unset or `false`, status-change calls and the prelim-testing Pass
write are short-circuited and a log line records what *would* have
happened.
`DRY_RUN=true` also suppresses these writes independently of this flag.

## Jira mocking

If you clone testing Jira files from
`git@gitlab.cee.redhat.com:jotnar-project/testing-jiras.git`
you can use them to work with pre-downloaded jira content instead of real Jira server.

Example:

`make run-triage-agent-standalone JIRA_ISSUE=RHEL-15216 MOCK_JIRA=true`

If used together with `DRY_RUN`, the agents won't edit the Jira files,
otherwise they will.

Example:

`make run-triage-agent-standalone JIRA_ISSUE=RHEL-15216 DRY_RUN=true MOCK_JIRA=true`

## Setup

### Required API Tokens & Authentication

- Copy templates:

```bash
cp -r templates .secrets
```

- Follow the comments to fill out the needed credentials.

Local Compose defaults to Konflux. For Konflux runs, log in to the gateway
OpenShift cluster before running `make start`, `make start-detached`, or an e2e
Make target. These targets refresh the token automatically before starting
Compose when `BUILD_BACKEND=konflux`. Set `BUILD_BACKEND=copr` in the project
`.env` or pass it to `make` to use Copr without token retrieval. Use a literal
`copr` or `konflux` value in `.env`. A shell environment or Make command-line
value takes precedence over `.env`; without
either, Konflux is used. The triage e2e target selects the backend after
installing any TMT-provided `.env` and `.secrets`. This is needed even for suites
that do not submit builds because the gateway validates its Konflux token at
startup. For other local Konflux builds, refresh the token manually before
starting the build.

This writes the short-lived service-account token to `.secrets/konflux/token`,
which the gateway reads for each build. Refresh it when a build returns 401; a
gateway restart is not needed. See [Konflux backend setup](docs/konflux-backend.md)
for the login command, required access, and remaining configuration.

The `mcp-gateway` requires a `keytab` file.

Steps to generate a personal kerberos keytab file:

```
> kinit <REDHAT_KERBEROS_ID>@IPA.REDHAT.COM

> kvno krbtgt/IPA.REDHAT.COM@IPA.REDHAT.COM
krbtgt/IPA.REDHAT.COM@IPA.REDHAT.COM: kvno = 1 # Note `kvno` value for the next step

> ktutil
ktutil:  addent -password -p <REDHAT_KERBEROS_ID>@IPA.REDHAT.COM -k 1 -f
Password for <REDHAT_KERBEROS_ID>@IPA.REDHAT.COM:
ktutil:  wkt /tmp/keytab
ktutil:  q

> kinit -kt /tmp/keytab <REDHAT_KERBEROS_ID>@IPA.REDHAT.COM
```

If last command is successful, move `/tmp/keytab` file to `.secrets/keytab` and set permissions to `644` so the user inside the container can read it.

This file should be kept secure as it can be used as a replacement for password-less authentication and impersonate the user.

To be able to access internal RHEL dist-git with your identity, update the `User` field in `files/internal_dist-git_ssh.conf` to match your `<REDHAT_KERBEROS_ID>` used in the keytab.

## Running the System

Please do not run `podman-compose up` directly; use the provided Makefile instead.

### Full Pipeline (Production)
```bash
# Start all agents and services
make start

# With options:
make start DRY_RUN=true                    # Skip Jira writes and MR creation; builds may push Git refs
make start AUTO_CHAIN=false                # Disable downstream queue routing (triage only)
make start DRY_RUN=true AUTO_CHAIN=false   # Combine both

# Process a JIRA issue
make trigger-pipeline JIRA_ISSUE=RHEL-12345

# Force triage of Y-stream CVEs (normally skipped)
make trigger-pipeline JIRA_ISSUE=RHEL-12345 FORCE_CVE_TRIAGE=true

# Manually enqueue a reproducer job (also used when TRIAGE_ENQUEUE_REPRODUCER=false)
make trigger-reproducer JIRA_ISSUE=RHEL-12345 PACKAGE=bind
make trigger-reproducer JIRA_ISSUE=RHEL-12345 PACKAGE=bind CVE_ID=CVE-2025-12345 FIX_VERSION=rhel-10.1
```

See [docs/reproducer_architecture.md](docs/reproducer_architecture.md#manual-queue-submit)
for full `trigger-reproducer` options.

**Environment variables:**
| Variable | Default | Description |
|----------|---------|-------------|
| `DRY_RUN` | `false` | Skip Jira writes and MR creation; build workflows may create forks or push Git refs |
| `AUTO_CHAIN` | `true` | Route triaged issues to downstream backport/rebase queues. Set to `false` to disable routing. |
| `MOCK_JIRA` | `false` | Use mock Jira API instead of real Jira |
| `JIRA_DRY_RUN` | `false` | Skip all Jira write operations (status, comments, labels, fields) while keeping reads working |
| `FORCE_CVE_TRIAGE` | `false` | Force triage of CVE issues that would normally be skipped (e.g. Y-stream CVEs) |
| `RHEL_CONFIG_PATH` | `rhel-config.json` | Path to `rhel-config.json` with RHEL version stream mappings. Set automatically by the CLI from `--secrets`; only needed when running agents directly. |

### Individual Agents Runs
```bash
# Test specific agents standalone
make JIRA_ISSUE=RHEL-12345 run-triage-agent-standalone
make PACKAGE=httpd VERSION=2.4.62 JIRA_ISSUE=RHEL-12345 BRANCH=c10s run-rebase-agent-standalone
make PACKAGE=httpd UPSTREAM_PATCHES=https://github.com/... JIRA_ISSUE=RHEL-12345 BRANCH=c10s run-backport-agent-standalone
make PACKAGE=httpd JIRA_ISSUE=RHEL-12345 BRANCH=c10s run-rebuild-agent-standalone
DRY_RUN=true make MR_URL=https://gitlab.com/redhat/rhel/rpms/expat/-/merge_requests/108 run-mr-testing-analyst-agent-standalone

# Or with dry-run
DRY_RUN=true make JIRA_ISSUE=RHEL-12345 run-triage-agent-standalone

# Force triage of a Y-stream CVE
make JIRA_ISSUE=RHEL-12345 FORCE_CVE_TRIAGE=true run-triage-agent-standalone
```

Use commas to delimit multiple patch/commit URLs in `UPSTREAM_PATCHES`.

The MR testing analyst agent finds the Jira issues an MR resolves from the `Resolves: RHEL-XXXXX` footers in
its commit messages; the description is read only when no commit names an issue. It analyzes only finished
results (a running gating pipeline or an unfinished NEWA run ends the run with nothing posted). The model
returns typed facts only; every GitLab and Jira comment is rendered in Python from those facts after they
are checked against the run's own results. Without `MR_URL` it runs in queue mode, consuming
`Task`s from `mr_testing_queue` whose metadata is `{"mr_url": "...", "gating": false}`; nothing enqueues them
yet, so push them by hand when testing (`gating: true` analyzes the OSCI gating pipeline instead of anewa/NEWA).
### Test Temporal triage

The live-model E2E suite submits through Temporal triage ingress in dry-run
mode. For a local run, start the rootless Podman socket with
`systemctl --user start podman.socket`. The controller starts its own
Temporal development server. Each case gets its own pod, Temporal task queue, worker, loopback MCP
gateway, and writable workspace. Each worker prepares its own mock repositories.
The local limit is three active triage pods, shared across test invocations.
The controller removes each pod and workspace when its case finishes and
cleans up its remaining pods and volumes if interrupted. Set up
the existing Jira and repository fixtures, then run the Make target. The metrics
table reports `TemporalTriageIngress` for the cases it ran.
[E2E fixture setup](CONTRIBUTING.md)

```bash
make run-triage-agent-e2e-tests DRY_RUN=true
```

The suite starts a local Temporal server and provisions a worker pod for each
case. To use an existing development server, set `TEMPORAL_TRIAGE_ADDRESS` to
an address reachable from the controller and execution pods. You can select
individual cases with `TRIAGE_E2E_PYTEST_ARGS='-k RHEL-278652'`.

Run the publication tests with a local Temporal server and a **disposable**
Valkey instance. The tests use the actual downstream queue names.

```bash
TEMPORAL_TEST_ADDRESS=127.0.0.1:7233 TEMPORAL_TEST_REDIS_URL=redis://127.0.0.1:6389/0 \
  uv run --extra test pytest \
  ymir/agents/triage/tests/integration/test_temporal_triage_publication.py
```

### Run triage through Temporal

Jira discovery, sweeps, the CLI, and retries submit directly to the issue
workflow `triage/<JIRA-KEY>`. The `triggered_by` value records whether work is
maintainer-triggered for Jira notifications and downstream routing. Admin
submissions use `retry` and follow the standard package policy unless
`--user-triggered` is passed.
The shared worker runs Temporal task queues.
OpenShift and local Compose provision a dedicated worker and gateway pod for
each request. The local Compose pipeline, standalone Make target, and
Compose-backed CLI and E2E tests use the host's rootless Podman API locally.
Start the user socket before using these entry points:

```bash
systemctl --user start podman.socket
```

Compose mounts `${XDG_RUNTIME_DIR}/podman/podman.sock` into the triage
controller. Set `YMIR_PODMAN_SOCKET` when using a different socket for the
same Podman instance. The limit of three active triage pods is shared by
local controllers and E2E invocations.

The OpenShift worker-pod template supplies the shared workspace and loopback
MCP gateway. A workflow's controller supplies `WorkerPodConfig` with its
worker module and image, and can override the deadline, resources, environment,
and gateway secret references. The worker module uses `serve_worker_pod` to
connect to Temporal, prepare the workspace, and report readiness. The workflow
registers its own Activities and uses `run_in_worker_pod` to provision,
monitor, and clean up the pod.
Each OpenShift triage pod requests 3 GiB of memory and has a 6 GiB combined
limit. The worker requests 1.5 GiB with a 3 GiB limit, the local-tools
container requests 512 MiB with a 1 GiB limit, and the privileged gateway
requests 1 GiB with a 2 GiB limit. Model-directed local tools use the shared
workspace through the loopback-only tools service. The worker alone mounts the
Temporal mTLS client key.
The OpenShift controller admits up to six active triage pods in its namespace
by default. Set `YMIR_TRIAGE_MAX_ACTIVE_PODS` to a positive integer in the
`temporal-triage-env` ConfigMap and restart the controller to change the cap.
Pod admission runs on the triage control queue in both OpenShift and local
Compose. Each OpenShift namespace uses one control queue so that one Temporal
workflow serializes all triage pod creation there. Before creating a pod, the
provisioner counts nonterminal pods through the OpenShift API.
Production and staging also share the cluster's quota for pods with an active
deadline. The shared Temporal admission workflow gives waiting requests from
an authorized `ymir_todo` label first access to a free pod slot. Requests in
the same priority tier keep their order while retrying for capacity, and active
pods finish normally. The provisioning timeout covers the wait for capacity,
pod scheduling, and initial readiness. Set `YMIR_TRIAGE_PROVISION_TIMEOUT_SECONDS`
to change the three-hour default. Once the pod is ready,
`YMIR_TRIAGE_ANALYSIS_TIMEOUT_SECONDS` sets the per-attempt time for triage
analysis and publication, which defaults to 43 minutes. The OpenShift pod
deadline is the sum of both timeouts plus a seven-minute buffer.
Set these variables to positive integers in the `temporal-triage-env`
ConfigMap and restart the controller for new requests. For local Compose,
set the same variables before starting the controller.
[Worker-pod template](openshift/templates/temporal-worker-pod.yml)

An admitted live request clears stale Ymir outcome labels and sets
`ymir_triage_in_progress` before provisioning its pod. The cleanup preserves
current coordination state and triggers for other requests.
An acknowledgement records the manual request ID and mode in Jira. The
published finding records the disposition, target and planned follow-up.
Jira comment attempts reconcile against a marker on a comment from the
authenticated Jira account. If Jira's response is lost and the comment is
still absent, retries check for the comment without submitting a second POST.
An unresolved outcome needs investigation. Redis records a delivery receipt
in the same Lua call that enqueues the task. Redis comment claims and delivery
receipts expire after seven days.

```bash
make run-triage-agent-standalone JIRA_ISSUE=RHEL-15216 DRY_RUN=true MOCK_JIRA=true
```

The target starts the Compose triage controller and its dependencies, including
Temporal, then submits a triage-only request and waits for its result. Compose
keeps the services running for subsequent requests and for inspecting history
at `http://localhost:8235`. `MOCK_JIRA` and the dry-run environment variables
configure the local controller and gateway when Compose brings them up.

Use `TEMPORAL_ADDRESS` to send the CLI to an existing controller. The CLI
prints the result of its own request. Use `--detach` to return after admission
and `--full` to request downstream processing. Reuse the request ID and dry-run
mode to reconnect to the same request while its Temporal history is retained.

```bash
TEMPORAL_ADDRESS=127.0.0.1:7235 uv run ymir RHEL-287570 \
  --dry-run --request-id triage-1
```

With no `TEMPORAL_ADDRESS`, the CLI submits to the Compose Temporal server
in the `ymir-cli` namespace and prints the same JSON result. The local Jira
fixtures and output directory options apply in this mode. Finish pending
Redis triage work before cutting over an existing OpenShift installation.
[OpenShift cutover](openshift/README.md#cut-over-triage-to-temporal)

Temporal gives retryable failures before publication up to `MAX_RETRIES`
triage attempts (three total by default). Each retry waits for backoff after
cleaning up the previous pod. Once publication starts, Jira writes and
downstream handoffs use their activity retry policies. Exhausted requests
are recorded as failed in Temporal and marked `ymir_triage_errored` in Jira.

Retry an issue marked `ymir_triage_errored` with
`make -C openshift retry-triage ISSUE=RHEL-12345`. Historical failures that
still have an `error_list` entry can be retried by error ID.
[Retry failed tasks](openshift/README.md#retrying-failed-tasks)

#### Coordinate a package stream in Temporal

The shared controller coordinates downstream fix handoffs in one Temporal batch
per exact package stream. It reads Jira once to freeze existing findings and
identify untriaged siblings, then submits those siblings through regular triage
ingress. The batch proceeds as soon as those triages finish or when the
sibling window expires, using the findings available at that point.
`YMIR_TRIAGE_SIBLING_WINDOW_SECONDS` sets the maximum wait for each new
batch and defaults to 20 minutes. Configure it as a positive integer in
the same ConfigMap or local Compose environment. If there are no pending
siblings, the batch proceeds immediately. Results that finish after the
deadline are available in Jira for a future batch.
Coordinated triage comments include a structured finding that the controller
uses to reconstruct downstream tasks for that future batch.

Coordination uses no Jira coordination labels or Valkey ownership index.
Normal terminal labels and Valkey enqueue receipts remain in use.
If a rebuild dependency is missing from the buildroot at release, the
controller posts a Jira comment with the blocker before applying
`ymir_postponed_dependency` so the dependency sweep can check it.

Use Temporal history and the `status` query to inspect a batch. Compatible
rebases with the same target version and rebuilds with the same dependency and
side tag can share a downstream handoff. Backports use the existing downstream
MR consolidation path.

A controller startup identity change aborts an in-flight batch, including after
a full cluster shutdown. Inspect Jira and GitLab for any downstream effects,
then add `ymir_todo` to an issue to start a fresh batch. There is no automatic
coordination recovery scan.

For rollback, suspend the fetcher and sweep CronJobs and stop other triage
submitters. Reconcile open package-stream workflows and their downstream
handoffs, then stop those workflows before transferring ownership.
[OpenShift cutover](openshift/README.md#cut-over-triage-to-temporal)

### CLI

The `ymir` CLI starts a triage controller and its infrastructure through
`compose.yaml` when you run it without `TEMPORAL_ADDRESS`.

- **temporal** runs the development server and exposes the UI at `http://localhost:8235`.
- **triage-cli** runs the control worker in the `ymir-cli` namespace and starts
  a Podman execution pod for each request.
- **mcp-gateway-cli** (port 8000) provides the controller's MCP gateway and the
  image and settings for each execution pod's gateway.
- **trace-server** (port 8082) — collects OpenTelemetry spans and serves a
  trace viewer UI.
- **valkey** — stores temporary delivery receipts for local publication.

These services are defined in `compose.yaml` under the `cli` profile.

#### First-time setup

1. Create secrets from templates (see [Setup](#setup) above for details on
   filling in credentials and generating a keytab):

   ```bash
   cp -r templates .secrets
   # Edit .secrets/beeai-agent.env  — set CHAT_MODEL and API credentials
   # Edit .secrets/mcp-gateway.env  — set GITLAB_TOKEN, JIRA_EMAIL, JIRA_TOKEN
   # Edit .secrets/rhel-config.json — configure RHEL version stream mappings
   # Place keytab in .secrets/keytab
   ```

2. When using Vertex AI models (`vertexai:` prefix in `CHAT_MODEL`), place the
   service account key in `.secrets/jotnar-vertex-dev.json`.

3. Start the rootless Podman socket with `systemctl --user start podman.socket`
   and install the CLI into a virtual environment:

   ```bash
   python -m venv .venv
   source .venv/bin/activate
   uv pip install -e .
   ```

#### Usage

```bash
# Run triage (always start with --dry-run)
ymir RHEL-12345 --dry-run
```

Temporal removes the execution pod before the CLI receives its result. The
CLI then stops `triage-cli` and `mcp-gateway-cli`. Temporal, the trace server,
and Valkey stay up. Select `ymir-cli` in the Temporal UI to see the workflow
history.

The `--compose-file` option defaults to `compose.yaml` in the current
directory. Pass a different path if running from elsewhere:

```bash
ymir RHEL-12345 --dry-run --compose-file /path/to/compose.yaml
```

##### Triage options

| Flag | Description |
|------|-------------|
| `--dry-run` | Skip Jira writes and downstream queues. **Always use for initial testing.** |
| `--force-cve-triage` | Force triage even when CVE eligibility check says to skip. |
| `--secrets PATH` | Path to secrets directory (default: `.secrets`). |
| `--compose-file PATH` | Path to compose.yaml for infrastructure containers (default: `compose.yaml`). |
| `--work-dir PATH` | Directory for the triage result JSON. A temporary directory is created if not specified. Each execution pod uses a separate temporary workspace for its clones. |
| `--mock-jira PATH` | Path to mock Jira data directory. Sets `MOCK_JIRA=true` and configures the mock data path for the gateway container. |

`--dry-run` and `--force-cve-triage` override any existing `DRY_RUN` /
`FORCE_CVE_TRIAGE` environment variables when set.

`GOOGLE_APPLICATION_CREDENTIALS` is only needed for `vertexai:` models. For
`anthropic:` or `gemini:` models, the API key from `beeai-agent.env` is
sufficient.

The CLI requests triage only by default. When connected to an existing
controller, use `--full` to request downstream processing.

#### Testing with mock Jiras

To test against mock Jira data from the
[testing-jiras](https://gitlab.com/redhat/ymir/testing-jiras) repository, use
the `--mock-jira` flag with the path to the mock data directory:

```bash
ymir RHEL-112546 --dry-run --mock-jira ../testing-jiras/jiras
```

This sets `MOCK_JIRA=true` and `JIRA_MOCK_FILES_HOST` automatically for the
mcp-gateway container. To switch back to real Jira, simply omit the flag.

**Monitoring:**
- Trace viewer: http://localhost:8082/

## How It Works

For detailed information about queue routing, label state transitions, and workflow diagrams, see the [Jira Label-Based Workflow Routing](jira_label_workflow_routing.md) documentation.

### Service triggering

Ymir bot processes issues assigned to `jotnar-project`.

Issues can be re-triggered through the workflow in two ways:
1. **Remove any existing `ymir_*` label** - allows the issue to re-enter the system on the next fetcher run
2. **Add the `ymir_retry_needed` label** - triggers workflow retry. Use cases include:
   - Package maintainers who have made changes (e.g., updated some fields, added links, commented)
   - Ymir team members after production code updates to resolve issues

## Troubleshooting

### Phoenix: Alembic migration failure after version rollback

When Phoenix is rolled back to an older version (e.g. v16 → v15), the database
contains an Alembic revision from the newer version that the older code doesn't
recognize. Phoenix crashes on startup with:

```
alembic.util.exc.CommandError: Can't locate revision identified by '0ff41b5b118f'
```

The fix is to stamp the database with the head revision the running Phoenix version
expects. For the v16 → v15 rollback, the known revisions are:

| Version | Alembic head revision |
|---------|-----------------------|
| v15     | `575aa27302ee`        |
| v16     | `0ff41b5b118f`        |

#### Fix locally (podman-compose)

1. Stop Phoenix:

   ```bash
   podman-compose stop phoenix
   ```

2. Stamp the database via `psql` on the phoenix-db container:

   ```bash
   podman-compose exec phoenix-db psql -U phoenix -d phoenix -c \
     "SELECT version_num FROM alembic_version;"

   podman-compose exec phoenix-db psql -U phoenix -d phoenix -c \
     "UPDATE alembic_version SET version_num = '575aa27302ee' WHERE version_num = '0ff41b5b118f';"
   ```

3. Start Phoenix again:

   ```bash
   podman-compose start phoenix
   ```

#### Fix in OpenShift

1. Scale down Phoenix:

   ```bash
   oc scale deployment phoenix --replicas=0
   ```

2. Find the head revision the current Phoenix image expects:

   ```bash
   oc debug deployment/phoenix --container=phoenix -- python3 -c "
   from alembic.config import Config
   from alembic.script import ScriptDirectory
   c = Config()
   c.set_main_option('script_location', '/usr/local/lib/python3.14/site-packages/phoenix/db/migrations')
   s = ScriptDirectory.from_config(c)
   print('Head revision:', s.get_current_head())
   "
   ```

3. Update the `alembic_version` in PostgreSQL (replace `OLD_REV` and
   `NEW_REV` with the values from the table above, or use step 2 output for a
   different version pair):

   ```bash
   oc exec deployment/phoenix-db -- psql -U phoenix -d phoenix -c \
     "SELECT version_num FROM alembic_version;"

   oc exec deployment/phoenix-db -- psql -U phoenix -d phoenix -c \
     "UPDATE alembic_version SET version_num = 'NEW_REV' WHERE version_num = 'OLD_REV';"
   ```

4. Scale Phoenix back up:

   ```bash
   oc scale deployment phoenix --replicas=1
   ```

The stamp only updates Alembic's tracking metadata — any extra columns or indexes
added by the newer version's migrations remain in the database. PostgreSQL tolerates
unused columns, so this is generally safe.

## Advanced Usage

### Automatic Issue Fetching
```bash
# Setup automatic issue fetching from JIRA
cp templates/jira-issue-fetcher.env .secrets/jira-issue-fetcher.env
make build-jira-issue-fetcher
make run-jira-issue-fetcher
```
