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

## Dependency Delivery Mode

Before the buildroot comparison runs, Ymir determines HOW the consumer package
receives the vulnerable code from the dependency:

| Delivery | Meaning | Verdict |
|----------|---------|---------|
| `runtime_shared_library` | The consumer dynamically links a shared object provided by the dependency; the vulnerable code is in the shared object, not in installed headers/inline code. | `not_directly_vulnerable` (no rebuild) |
| `compiled_in` | Static link, vendored/compiled source, or header/inline/ABI exposure. | existing `already_fixed`/`rebuild_needed`/`clarification` flow |
| `unknown` | Cannot determine. | fall back to the deterministic classifier; still unknown → existing flow |

Two layers produce the delivery mode:

1. The CVE applicability agent classifies it from the prepared source tree
   (`delivery`, `header_or_abi_exposure`). `header_or_abi_exposure=True` always
   forces the compiled-in path.
2. When no applicability verdict exists, the deterministic classifier
   (`ymir/common/link_mode.py`) cross-checks the spec (via `specfile`) and Brew
   RPM metadata: a `Requires` soname of the consumer that matches a `Provides`
   soname of the fixed dependency establishes `runtime_shared_library`.
   Bundled/vendored markers are checked before soname matching so a vendored
   source tarball is never misclassified as dynamic.

`installed_pkgs.log` is buildroot evidence: it proves which packages were
present at build time, not how the consumer links them at runtime. For a
dynamic consumer it is deliberately bypassed — the fix ships with the
dependency's rebuilt shared object, so the consumer needs no rebuild of its
own.

## Result Contract

`verify_package_built_with_fixed_dependency()` returns an immutable
`VerificationOutcome` containing:

- `verdict`: `already_fixed`, `rebuild_needed`, `not_directly_vulnerable`, or
  `clarification`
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
