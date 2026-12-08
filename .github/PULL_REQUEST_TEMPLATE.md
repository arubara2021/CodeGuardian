<!--
Every gate below is a command that exists in this repository. Run them;
do not tick a box you did not execute. A checklist item marked "skipped"
with a reason is more useful than one marked "done" without evidence.
-->

## What this changes

<!-- One paragraph. What behaviour is different after this merges? -->

## Which phase owns the files you touched

<!--
Rule 1: a file delivered by a completed phase is settled. Modifying one
requires explicit written approval recorded in the PR, not implied by
review. List every settled file you changed and the approval that covers it.
-->

| Settled file touched | Phase that delivered it | Approval |
|---|---|---|
| | | |

- [ ] No settled file was modified, **or** every modification above has recorded approval.

## Gates run

Paste the actual tail of each command. "Passed" without output is not evidence.

- [ ] `just lint-python` — ruff check + format check on `python/ tests/ scripts/`
- [ ] `just lint-rust` — `cargo fmt --check` + `cargo clippy --workspace --all-targets -- -D warnings`
- [ ] `python scripts/preflight.py` — syntax, runtime contract, daemon wiring
- [ ] `just test-python` — `pytest tests/unit/ tests/contracts/ tests/integration/`
- [ ] `just test-rust` — `cargo test --manifest-path rust/Cargo.toml --workspace`
- [ ] `just test-e2e` — `pytest tests/e2e/`
- [ ] `just integration` — `python scripts/integration_phase.py`, 17 sections
- [ ] `just validate-schemas` — 15 schemas against draft 2020-12
- [ ] `bash scripts/cli_gate.sh` — 13 behaviour checks, zero API spend

Or simply: `- [ ] just ci` (lint + test + test-e2e + integration + validate-schemas)

### Test boundary

<!--
The skipped / xfailed / xpassed counts matter as much as the passing count.
A known-gap test that starts passing unexpectedly is a signal, not a bonus.
Phase 15 closed at: 2046 passed, 14 skipped, 7 xfailed, 5 xpassed.
-->
before: ____ passed, ____ skipped, ____ xfailed, ____ xpassed
after: ____ passed, ____ skipped, ____ xfailed, ____ xpassed

- [ ] No previously-passing test now fails.
- [ ] Every change in the skip/xfail counts is explained below.

## Honesty checks

These are the failure modes this project has actually shipped and had to fix.

- [ ] **No assertion that cannot fail.** No `assert X or True`, no `assert isinstance(sorted(...), list)`, no query for a value the schema's CHECK constraint forbids.
- [ ] **No placeholder that exits zero.** An empty script succeeds silently; a new script either does its job or exits non-zero.
- [ ] **No fabricated value.** An unreadable artifact reports a reason, not a zero. An unpriced cost says unpriced, not pending.
- [ ] **No silent substitution.** A test that patches a production name uses `raising=True`, so a wrong name fails loudly instead of becoming a no-op.
- [ ] **Skips carry reasons.** `pytest -rs` output is pasted for any new skip.

## Contracts and schemas

- [ ] No schema was edited, **or** the change is additive with a version decision recorded.
- [ ] `schemas/run-summary.json` stays v1.1 with `additionalProperties: false`; new fields went into `extensions`.
- [ ] New public API is exported in the module's `__all__` and reachable from the package root.

## Deferred register

<!--
Anything this PR deliberately does not do goes in BUILD_STATE.md's deferred
register. An unrecorded gap is indistinguishable from an oversight.
-->

- [ ] Every known limit this PR leaves open is recorded in `BUILD_STATE.md`.

## Notes for the reviewer

<!-- Anything surprising, any place you were unsure, any command you could not run and why. -->
