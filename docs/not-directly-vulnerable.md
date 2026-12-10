# Not Directly Vulnerable

## Semantics

A triage resolution for CVE tickets against a consumer package `P` whose only
exposure to the vulnerability is a **dynamically linked dependency** `D`
(e.g. `foo` → `libssl.so.3` from `openssl-libs`):

> `P` contains no vulnerable code of its own. The vulnerable code is in a
> dynamically linked dependency `D`, a separate package. Updating `D` fixes `P`
> at runtime through the shared object. No rebuild or change of `P` is
> required.

The Jira comment recommends **"Won't Do / Not a `<PACKAGE>` vulnerability"**
and names the dependency component that actually carries the fix (plus its
issue key and fixed build, when known, and the linked sonames). The fixed
build is looked up for the comment only when the dependency issue carries no
security level — the comment audience is every Red Hat employee while the
lookup runs with the service account — and soname entries that cannot
display as a literal library name (line breaks, Jira markup) are discarded.

## When it applies

| Delivery mode | Meaning | Outcome |
|---------------|---------|---------|
| `runtime_shared_library` | `P` dynamically links a shared object provided by `D`; the vulnerable code is in the shared object, not in installed headers/inline code. | `not-directly-vulnerable` |
| `compiled_in` | Static link, vendored/compiled source, header/inline/template exposure, or an ABI/soname change. | `rebuild` (or `postponed_dependency` while `D`'s fixed build is unavailable) |
| `bundled_prebuilt` | `P` re-ships a pre-built artifact verbatim. | `backport` / `not-affected` (existing branch) |
| `unknown` | Cannot determine. | `clarification-needed` |

Key properties:

- The outcome does **not** wait for the dependency's fixed build to ship: the
  Jira ticket is against `P`, and updating `D` fixes `P` at runtime whenever
  it lands.
- `postponed_dependency` is reserved for packages that are **directly
  affected** (compiled-in) and blocked on the dependency's fixed build; when
  the delivery mode cannot be confirmed as `runtime_shared_library`, a
  dependency without a fixed build postpones rather than queueing a rebuild
  that cannot pick up the fix yet. The dependency sweep lifts the wait using
  the target branch and the dependency component recorded in the postponement
  summary (the blocker's Jira components can name something else), and
  re-triages the consumer when the blocker finished in either terminal status
  (`Done`/`Closed`) without a fix — a dropped fix can never lift the wait on
  its own. Triage, in turn, never re-creates that postponement: when the
  finished blocker is still the selected dependency, it asks for a
  replacement fix instead of restoring the wait (the verified runtime-only
  resolution stands regardless).
- Trigger labels (`ymir_todo`, `ymir_todo_triage`, `force_cve_triage`) do not
  override the delivery-mode decision.
- An **explicitly requested** rebuild (the issue text asks for a rebuild of
  this package) is never resolved `not-directly-vulnerable` on its own: when
  the linkage analysis shows the consumer only links the shared library, the
  workflow asks the requester to confirm — quoting the linkage evidence —
  before closing the ticket. The request is detected whatever the initial
  triage outcome (rebuild, postponement or clarification) and from every
  conversion site. The rebuild itself follows the same delivery-mode
  decision as any other ticket; infer-only rebuilds (no explicit request)
  are resolved directly with the evidence quoted in the comment.
- When the applicability analysis finds the package **re-ships a pre-built
  artifact** (`bundled_prebuilt`), a rebuild cannot update the bundle, so the
  workflow requests clarification instead of queueing a rebuild.

## How it is determined

The resolution is an **internal verified outcome** (like `already-fixed`): the
LLM never emits it directly — `validate_triage_output` rejects it. The
workflow sets it from two layers:

1. **CVE applicability agent** — classifies `delivery` and
   `header_or_abi_exposure` from the prepared source tree. A
   `runtime_shared_library` verdict closes the ticket only when the agent
   explicitly assessed the header/ABI exposure as absent and recorded the
   delivery evidence; otherwise the decision falls through to the verifier.
2. **Deterministic verifier** (`ymir/common/link_mode.py`) — cross-checks the
   spec (via `specfile`) and Brew RPM `Requires`/`Provides` sonames. Used when
   the applicability agent produced no usable verdict (agent failure or a
   skipped check). The spec comes from the applicability path's local clone;
   when there is none (a non-CVE rebuild request, which bypasses that path),
   the workflow clones the package's dist-git branch — read-only, no
   lookaside sources, no `%prep` — so those tickets are linkage-checked too.
   A missing target branch gets the closest spec the applicability path would
   use: the historical base commit of the latest candidate build for an older
   z-stream, or the CentOS Stream branch for a pending current one; if the
   older stream's base cannot be resolved, the linkage stays unverified
   rather than substituting today's Stream packaging. A *failed* clone never
   substitutes either: both stand-ins require the branch's absence to be
   confirmed (the same branch-existence lookup the applicability path uses),
   because a transient fetch error on an existing branch would otherwise
   drive terminal decisions from a different tree's packaging.
   Its spec-only fallback (no consumer build to inspect) closes the ticket
   **only** when the applicability agent explicitly assessed the header/ABI
   exposure as absent; without that assessment the linkage evidence goes to
   a human via `clarification-needed` — with the linked sonames quoted and
   the reviewer asked to check header, inline-code and ABI exposure.

Both layers are conservative: bundled/vendored/static markers win over
dynamic matching, and unknown evidence (including an unparseable spec, or a
spec whose macro expansion would execute code) yields `clarification-needed`,
never a silent close. Shipped builds are authoritative: once a consumer
build is selected, its RPM `Requires` — matched, absent or incompatible —
decide, and the spec is never consulted to override what actually shipped.

### Limitations

- Soname sets are matched **per architecture**: a dynamic verdict requires the
  fixed dependency to provide the required soname on *every* architecture on
  which the consumer requires it, so one architecture's match cannot mask
  another's missing provider. Only the spec-only fallback is package-wide —
  spec declarations carry no architecture information. The `-static`
  BuildRequires marker (checked before soname matching) covers the common
  mixed-link case.
- Matching retains symbol-version capabilities and compares them exactly.
  A requirement that targets a library the fixed dependency provides must be
  satisfied in full — a surviving bare `libfoo.so.1` cannot mask a dropped
  `libfoo.so.1(FOO_1.2)` — on every architecture and for spec-declared
  requires alike. A library removed *entirely* by the update is attributed
  through its naming pattern (a component Foo ships libraries whose stems
  start with `libfoo`) so a dropped sibling library cannot ride along a
  surviving match. Two residuals remain: consumers requiring only the bare
  soname against a library that keeps the soname while dropping individual
  symbol versions, and components whose library names bear no relation to
  them (openssl's `libssl`/`libcrypto`) — both would need ELF symbol/SONAME
  ownership data the name-level RPM metadata used here cannot express.
- When the applicability agent produced no verdict at all, the deterministic
  fallback cannot assess header/inline-code exposure; it relies on the
  package's explicit `Requires:` sonames, which imply runtime-only
  consumption — and, being unable to rule out header exposure, it asks a
  human rather than closing.

## Terminal label

`ymir_triaged_not_directly_vulnerable` is terminal: the issue is not re-triaged
by sweeps, no rebuild task is queued, and no reproducer is enqueued. Ymir posts
a comment and applies the label; no Jira status/resolution transition is made.
