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
issue key and fixed build, when known, and the linked sonames).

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
  that cannot pick up the fix yet.
- Trigger labels (`ymir_todo`, `ymir_todo_triage`, `force_cve_triage`) do not
  override the delivery-mode decision.
- Explicit rebuild requests follow the same delivery-mode decision as any
  other ticket. If the linkage analysis shows the consumer only links the
  shared library, the ticket is resolved `not-directly-vulnerable` **with the
  linkage evidence quoted in the comment** rather than rebuilt blindly; a
  requester who still wants the rebuild can re-open and trigger it manually.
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
   skipped check) — the spec comes from the applicability path's local clone,
   so non-CVE rebuild requests, which bypass that path, are currently not
   linkage-checked (follow-up).

Both layers are conservative: bundled/vendored/static markers win over
dynamic matching, and unknown evidence (including an unparseable spec) yields
`clarification-needed`, never a silent close.

### Limitations

- Soname sets are matched package-wide, not per architecture: in the unlikely
  case that one architecture of a multi-arch package links the shared library
  while another compiles it in, the package-wide verdict follows the majority
  signal. The `-static` BuildRequires marker (checked before soname matching)
  covers the common mixed-link case.
- Matching is at the soname level, not the symbol-version level. A soname
  change (the common ABI break) is detected — the required soname is no
  longer provided, so no dynamic verdict is returned — but a library that
  keeps its soname while dropping individual symbol versions is not.
- When the applicability agent produced no verdict at all, the deterministic
  fallback cannot assess header/inline-code exposure; it relies on the
  package's explicit `Requires:` sonames, which imply runtime-only
  consumption.

## Terminal label

`ymir_triaged_not_directly_vulnerable` is terminal: the issue is not re-triaged
by sweeps, no rebuild task is queued, and no reproducer is enqueued. Ymir posts
a comment and applies the label; no Jira status/resolution transition is made.
