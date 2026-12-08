---
name: Bug report
about: Something behaved incorrectly, or reported success while doing nothing
title: "[bug] "
labels: ["bug"]
assignees: []
---

## What happened

<!-- The observed behaviour. Include the exact command. -->

```
cg ...
```

## What you expected

## Typed error code

CodeGuardian errors carry a domain code. Paste it rather than paraphrasing.

```
[ERROR_CODE] message
```

- [ ] There was no error — the command reported success

> A command that exits 0 while doing nothing is a bug worth reporting.
> Empty scripts and tautological assertions have both caused that here.

## Reproduction

1.
2.
3.

## Environment

| Item | Value |
|---|---|
| `cg --version` | |
| `python --version` | |
| `rustc --version` | |
| OS / WSL or native | |
| Install path (`just install` / `just build` / wheel) | |

## Daemon state

```
cg daemon status
cg config doctor --offline
```

## Audit integrity

If a run was involved, paste the chain verification. A broken chain is a
different class of bug from a failed run.

```
cg audit <run-id>
```

## Was anything applied?

- [ ] `--apply` was used
- [ ] `apply = false` (analysis only)
- [ ] Not a run

## Logs

```
<paste the relevant stderr, or `cg daemon logs -n 80`>
```
