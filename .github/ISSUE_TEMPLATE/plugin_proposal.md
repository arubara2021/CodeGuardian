---
name: Plugin proposal
about: Propose a language, provider, tool, verifier, reporter, sandbox, or context plugin
title: "[plugin] "
labels: ["plugin"]
assignees: []
---

## Manifest

`schemas/plugin-manifest.json` v1.2 is `additionalProperties: false`. Fill
every required field; a proposal missing one cannot be admitted.

```json
{
  "name": "",
  "version": "",
  "type": "",
  "interface_version": "",
  "description": "",
  "capabilities": [],
  "permissions": {
    "filesystem": "",
    "network": false
  }
}
```

### Required fields

| Field | Constraint | Your value |
|---|---|---|
| `name` | `^[a-z0-9-]+$` — lowercase, digits, hyphens only | |
| `version` | semver `^\d+\.\d+\.\d+$` | |
| `type` | one of `language`, `provider`, `tool`, `verifier`, `reporter`, `sandbox`, `context_provider` | |
| `interface_version` | `^\d+\.\d+$` | |
| `permissions.filesystem` | one of `none`, `sandbox_only`, `read_only`, `full` | |
| `permissions.network` | boolean | |

### Optional permissions

- `process_spawn` — boolean. Justify it: the audit hook denies spawns
  unless this is declared, and a spawn during a tool call is an escape.
- `env_read` — array of environment variable names. Intersected with the
  caller's authority; it can only narrow.

## If `type` is `language`

| Field | Constraint | Your value |
|---|---|---|
| `language.name` | | |
| `language.tree_sitter_grammar` | | |
| `language.test_runner` | | |
| `language.reliability_tier` | `high` or `best-effort` | |
| `language.blast_scope` | `same-file` or `cross-file` | |
| `language.kernel_extensible` | boolean | |
| `language.grammar_path` | **required when `kernel_extensible` is true** | |

**On `blast_scope`.** Every bundled plugin ships `same-file` because the
kernel's cross-file call resolution is incomplete (G-16 in `BUILD_STATE.md`).
Declaring `cross-file` while the kernel cannot resolve across files makes
the blast engine silently under-report callers. If you claim `cross-file`,
explain what resolves it.

**On `kernel_extensible`.** Set `false` if the kernel already compiles the
grammar — Python, TypeScript, JavaScript, Java, Go, Rust, C, C++. Set `true`
for a language the kernel does not ship, and provide `grammar_path`:

- Linux `lib/libtree_sitter_<language>.so`
- macOS `lib/libtree_sitter_<language>.dylib`
- Windows `lib/tree_sitter_<language>.dll`

You are responsible for platform-specific wheels. A missing file for the
running platform must raise `PLUGIN_LOAD_FAILED` with a clear message.

## What it does

<!-- For a tool: the input schema and the output shape. For a verifier: the
     lens it applies and what a `fail` verdict means. For a reporter: the
     format and whether an existing writer already emits it. -->

## Does something already do this?

Four SARIF writers already exist. A fifth was refused. Check the bundled
plugins before proposing a new one.

## How it is tested

Name the contract test it must satisfy:
`tests/contracts/test_{tool,verifier,reporter,language,provider}_contract.py`.
