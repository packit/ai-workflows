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
  affected** (compiled-in) and blocked on the dependency's fixed build.
- Trigger labels (`ymir_todo`, `ymir_todo_triage`, `force_cve_triage`) do not
  override the delivery-mode decision.
- An explicit rebuild request in the issue text routes to
  `clarification-needed` so a human confirms, rather than a silent override.

## How it is determined

The resolution is an **internal verified outcome** (like `already-fixed`): the
LLM never emits it directly — `validate_triage_output` rejects it. The
workflow sets it from two layers:

1. **CVE applicability agent** — classifies `delivery` and
   `header_or_abi_exposure` from the prepared source tree. A
   `runtime_shared_library` verdict without header/ABI exposure converts a
   rebuild/postponed/clarification dependency CVE immediately.
2. **Deterministic verifier** (`ymir/common/link_mode.py`) — cross-checks the
   spec (via `specfile`) and Brew RPM `Requires`/`Provides` sonames. Used when
   the applicability agent is unavailable (e.g. non-CVE rebuild requests).

Both layers are conservative: bundled/vendored markers win over dynamic
matching, and unknown evidence yields `clarification-needed`, never a silent
close.

## Terminal label

`ymir_triaged_not_directly_vulnerable` is terminal: the issue is not re-triaged
by sweeps, no rebuild task is queued, and no reproducer is enqueued. Ymir posts
a comment and applies the label; no Jira status/resolution transition is made.
