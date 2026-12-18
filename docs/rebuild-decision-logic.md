# Rebuild Decision Logic

How Ymir determines whether a package needs to be rebuilt for a dependency fix.

## Decision Flow

1. Search Jira for closed and active issues with **Fixed in Build** set.
2. Parse each Jira value once, then resolve it against Brew.
3. Query the target stream's explicit Brew tags with inheritance enabled.
4. Select the highest authoritative NEVR among accepted closed builds.
5. Fetch `installed_pkgs.log` for every architecture produced by that build.
6. Resolve matching installed binary RPM NEVRAs to their source-package NEVRs.
7. Compare the observed source NEVR with the required dependency NEVR.

Jira values are references, not authoritative package identities. Brew metadata
supplies the epoch used for ordering and comparison. NVR strings are produced
again only at API and display boundaries.

## Release Stream Membership

Dist tags do not establish release-stream membership. A build can be available
through a target tag regardless of its dist tag, including through tag
inheritance.

For a branch `B`, Ymir queries these explicit tags:

| Fix Version | Accepted | In Progress |
|-------------|----------|-------------|
| Y-stream | `B`, `B-pending` | `B-candidate` |
| Z-stream | `B`, `B-z-pending` | `B-z-candidate` |

Each query uses `listTagged(package=..., inherit=True, latest=False)`. The exact
Brew build ID, not an NVR substring or tag-name prefix, determines membership.
`latest=False` is required because a Jira reference can legitimately identify a
build that is no longer latest.

Candidate selection follows these rules:

- Select the highest accepted closed build.
- A higher out-of-stream or in-progress build cannot hide a lower accepted build.
- An active accepted/in-progress build blocks a rebuild verdict.
- If all resolved closed references are outside the stream, request clarification.
- Missing or malformed reference metadata requests clarification.

A Brew stream-query failure raises `TransientInfrastructureError`; stream checks
never fail open.

## Installed Package Evidence

Ymir gets the installable binary RPM names produced by the fixed dependency
build, excluding source, debuginfo and debugsource RPMs. It parses every valid
installed package record as `NEVRA`, resolves each unique matching NEVRA to its
source-package `NEVR` once, and aggregates the result by architecture.

- Every architecture agrees and observed NEVR >= required NEVR: already fixed.
- Observed NEVR < required NEVR: rebuild needed, unless a newer active build exists.
- Different source NEVRs across architectures: clarification.
- Dependency absent from only some architectures: clarification.
- Binary RPM cannot be resolved to its source package: clarification.
- Multiple installable binary RPMs: clarification because Ymir cannot determine
  which binary RPM carries the relevant fixed code.
- Dependency absent from all complete logs: rebuild needed.

The verifier does not scan all newer dependency builds for renamed binary RPMs.
When exact-name evidence is absent or older than the required source NEVR, it
also resolves unknown installed NEVRAs through Brew and keeps those whose source
component is the dependency. Exact fixed/newer evidence remains conclusive, so
normal buildroots do not fan out across unrelated RPMs. Fallback source
resolution is capped at 64 RPMs and 30 seconds, with 10-second Brew call
timeouts. If exact old evidence exists and a normal buildroot exceeds the
optional rename-search budget, coverage is incomplete and verification
clarifies rather than recommending a rebuild; incomplete fallback coverage never
authorizes a negative verdict.

## Missing Logs

HTTP 404/410 means a log is confirmed absent. Other HTTP, decoding, transport or
timeout failures are transient and retry.

- Some architecture logs missing: clarification.
- All logs missing and package completed before the dependency build: rebuild needed.
- All logs missing and package completed at/after the dependency build: clarification.
- Completion timestamps missing or incomparable: clarification.

Build order alone never proves that the fixed dependency was available in the
buildroot.

## Answered Clarifications

A clarification comment asks the maintainers a question the agents cannot
answer from the available evidence. The triage model reads the whole comment
thread: when any comment answers a previous clarification question about
existing-build evidence, the model treats the answer as authoritative
evidence, bases its resolution on it, and references that comment by its
Jira comment id via the `maintainer_answer_comment_id` output field.

The deterministic verifications always re-run — Jira data the maintainer
may have corrected is re-read from scratch, so a corrected dependency field
or a valid build passes on its own and an existing fix can still be
recognized. Only the *repeated question* is suppressed: when a verification
falls back to the same clarification that was already posted on the issue
by a Ymir bot account (matched by the typed reason, or the findings text for
the already-fixed cross-check), the model references an answer comment
posted after that clarification, and the workflow
deterministically verifies that comment — it must exist in the thread, must
not be one of the Ymir bots' comments, and its author must be verified
against the Red Hat Employee Jira group (the shared `is_rh_employee`
helper the webhook uses). Only then does the model's answer-informed result
stand instead of re-asking; a new or unverified question is always asked.
Fail closed on any lookup error. The rebuild buildroot check always runs.

## Result Contract

`verify_package_built_with_fixed_dependency()` returns an immutable
`VerificationOutcome` containing:

- `verdict`: `already_fixed`, `rebuild_needed`, or `clarification`
- selected Jira reference and authoritative Brew build
- required dependency build
- dependency NEVR actually observed in build logs, when available
- typed clarification reason and details
- immutable evidence used to render a bounded Jira report

## Failure Classification

Transient failures raise `TransientInfrastructureError` and retry:

- Jira query outages or invalid service responses
- Brew build/tag/RPM query outages
- build-log HTTP, transport, timeout, or decoding failures
- incomplete candidate sets caused by service failures

Permanent data problems request clarification:

- malformed Jira Fixed in Build
- build missing from Brew
- mismatched package identity
- invalid Brew metadata
- invalid fix version or missing stream configuration
- incomplete or conflicting architecture evidence
