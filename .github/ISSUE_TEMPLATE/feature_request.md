---
name: Feature request
about: Propose a capability or a change to an existing one
title: "[feature] "
labels: ["enhancement"]
assignees: []
---

## The problem

<!-- What can you not do today? Describe the task, not the solution. -->

## What you want to happen

## Where it belongs

| Item | Value |
|---|---|
| Phase / module | |
| New file or existing file | |
| Public surface affected | |

## Does it touch a settled invariant?

Rule 1: a completed phase's files are not edited without explicit approval.
The orchestrator, the loop, the plugin registry, the evidence bus, the
verifier stack, and the MCP policy layers are settled.

- [ ] Additive only — new file, or a new optional parameter with an
      unchanged default
- [ ] Behavioural change to a settled file — approval will be needed
- [ ] Not sure

## Alternatives considered

<!-- Including "do nothing". A feature that duplicates an existing tool
     should say why the existing one is insufficient. -->

## How we would know it works

Name the assertion. "It should work" is not a gate.

## Cost

- [ ] New runtime dependency
- [ ] New dev dependency
- [ ] New tool the user must install
- [ ] None of the above
