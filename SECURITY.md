# Security Policy

CodeGuardian executes untrusted code, modifies real Git repositories, and produces a cryptographic audit chain that downstream systems may rely on. Security vulnerabilities are taken seriously and are handled through a private, coordinated disclosure process.

**Do not open a public GitHub issue for a security vulnerability.** Use the private channel described below.

## Supported Versions

| Version | Supported |
|---------|-----------|
| 1.4.x   | Yes       |
| 1.3.x   | No        |
| 1.2.x   | No        |
| 1.1.x   | No        |
| 1.0.x   | No        |

Only the most recent minor version receives security fixes. An older version is supported if the fix has not yet landed on the current minor, which is rare.

## Reporting a Vulnerability

Use [GitHub Security Advisories](https://github.com/arubara2021/CodeGuardian/security/advisories/new) to open a private report. This is the primary channel. It keeps the report private until a fix and an advisory are ready, and it produces a CVE automatically when the advisory is published.

If the GitHub advisory flow is unavailable to you, send a direct message to [@arubara2021 on GitHub](https://github.com/arubara2021). Do not include exploit details in the first message. Say only that you have a security report and ask for a private channel.

### What to include in the report

A useful report includes:

- The affected version, from `cg --version`.
- The environment: operating system, Python version, Rust version, and the sandbox backend in use (bubblewrap, seatbelt, docker, or firecracker).
- A minimal reproduction. If the reproduction requires a specific repository shape, include the fixture or a description of the shape.
- The impact. What can an attacker do, and what privileges do they need to start with?
- A suggested fix, if one is obvious. This is optional.

A report that says "the sandbox is broken" without a reproduction cannot be triaged. A report that includes a failing test or a minimal artifact is worth more than a long prose description.

### Response timeline

| Stage | Timeline |
|-------|----------|
| Acknowledgment of receipt | Within 72 hours |
| Initial triage and severity assessment | Within 7 days |
| Fix or mitigation plan shared with reporter | Within 14 days |
| Coordinated disclosure | 90 days from the initial report, or sooner if a fix ships |

If the vulnerability is already public, or if the fix is unusually large, the timeline is negotiated with the reporter. The 90-day window is a default, not a contract. The goal is a fix that actually closes the gap, not a rushed patch that closes the tracking issue.

## What is in scope

The following areas are covered by this policy. They are the components whose failure is a security incident, not just a bug.

### Sandbox isolation

The sandbox is the boundary between untrusted repository code and the host. A vulnerability is in scope if it allows code running inside the sandbox to:

- Read or write files outside the bind-mounted working directory.
- Reach the network when the sandbox policy says the network is sealed.
- Escape the process, PID, IPC, or UTS namespace created by `bwrap`.
- Exceed the configured memory, CPU, or process quotas.
- Survive the `--die-with-parent` guarantee or survive a `SIGKILL` from the timeout wrapper.
- Execute a forbidden environment variable (`LD_PRELOAD`, `PYTHONPATH`, `NODE_OPTIONS`, and the rest of the list in `crates/codeguardian-sandbox/src/backend.rs`).

Relevant code: `rust/crates/codeguardian-sandbox/` (bubblewrap, docker, firecracker, seatbelt backends), `python/codeguardian/core/sandbox/`, `python/codeguardian/core/orchestrator/sandbox_adapter.py`.

### Audit chain integrity

The audit chain is the tamper-evidence layer. A vulnerability is in scope if it allows:

- A modification to a recorded entry that does not break the hash chain on verification.
- Truncation of the tail of the chain without detection by the external anchor.
- Reordering of entries without detection.
- Forgery of an entry by a party who does not control the process that wrote the entry.
- A write to the audit file from the Python process, bypassing the Rust writer.

The external anchor uses HMAC-SHA256 with a key stored in the OS keyring. A vulnerability in the key handling, the signing path, or the verification path is in scope.

Relevant code: `rust/crates/codeguardian-audit/`, `python/codeguardian/core/orchestrator/audit_anchor.py`, `python/codeguardian/cli/wiring.py` (the `append_audit_entry` function).

### Plugin permission enforcement

Plugins are the extension surface. A vulnerability is in scope if it allows a plugin to:

- Perform an action its manifest does not declare. The manifest declares filesystem level (`none`, `sandbox_only`, `read_only`, `full`), network, `process_spawn`, and `env_read`.
- Escape the permission set of the dispatch that invoked it. Capability attenuation intersects the parent's permissions, the agent's declared permissions, and the skill manifest. A plugin must not gain authority by being dispatched.
- Trigger a fallback model call after a side effect has already occurred. The `side_effect_guard` prevents this.
- Poison the tool catalog. A changed description hash revokes admission and re-enters quarantine.

Relevant code: `python/codeguardian/core/plugins/permissions.py`, `python/codeguardian/core/plugins/path_guard.py`, `python/codeguardian/core/orchestrator/capability_attenuation.py`, `python/codeguardian/core/skills/security.py`.

### MCP boundary

The MCP integration is the outbound egress surface. A vulnerability is in scope if it allows:

- An outbound tool call to reach a host that is not on the server's `allowed_hosts` list.
- A poisoned tool result to reach a caller without passing through the quarantine layer.
- A tool description change to go undetected (the catalog pins the description hash on admission).
- A spawned subprocess during a tool call. `process_spawn` is forced off for the duration of an MCP egress scope, because a spawn during a tool call is an escape attempt.

Relevant code: `python/codeguardian/core/mcp/egress.py`, `python/codeguardian/core/mcp/quarantine.py`, `python/codeguardian/core/mcp/catalog.py`, `python/codeguardian/core/mcp/session_pool.py`.

### Path traversal in file operations

CodeGuardian reads repository files, writes spliced candidates into the target file, and reads artifacts from the audit directory. A vulnerability is in scope if it allows a path to escape its intended root:

- `PyCPG.function_source` resolves paths under `clone_root` and rejects symlinks and `..` escapes.
- `SandboxExecutorAdapter.write_file` refuses writes outside the sandbox working directory.
- `parse_diff_paths` in `deterministic_gate.py` rejects absolute paths, drive-qualified paths, `..` traversal, and symlink creation or modification.

Relevant code: `rust/crates/codeguardian-pyo3/src/kernel.rs` (`resolve_under_root`), `python/codeguardian/core/orchestrator/sandbox_adapter.py`, `python/codeguardian/core/orchestrator/deterministic_gate.py`.

### Deterministic veto bypass

The pipeline's central guarantee is that deterministic evidence overrides model judgment. A vulnerability is in scope if it allows:

- A model's `pass` verdict to be certified while the pre-scan shows `FAIL`.
- A diff to reach the verifiers without passing through `deterministic_gate`.
- A `FAIL: mypy:` or `FAIL: pytest` result to be silently stripped before the correctness verifier sees it.

Relevant code: `python/codeguardian/core/agents/_verifier_common.py` (`apply_veto`), `python/codeguardian/core/agents/correctness_verifier.py`, `python/codeguardian/cli/wiring.py` (`SandboxVerifyAgent.run`).

### Cross-family independence bypass

The three verifiers must come from a different model family than the writer. A vulnerability is in scope if it allows:

- A verifier to run on the writer's family while the router believes it is running on a different family.
- A fallback chain to route the writer and a verifier to the same family without the router raising `SYS_INVARIANT_VIOLATED`.
- A malformed registry to silently disable the constraint.

Relevant code: `python/codeguardian/core/providers/fallback_router.py` (`_excluded_families_for`), `python/codeguardian/core/providers/registry.json`.

### Secret leakage

Credentials are read from environment variables or the OS keychain and are passed to provider adapters. A vulnerability is in scope if it allows:

- A credential to appear in an audit entry, a log line, an error message, or a model prompt.
- A credential to be included in the diff, the blast radius report, or any other artifact.
- A credential to reach the model provider's endpoint through a host other than the one declared in the configuration.

Relevant code: `python/codeguardian/core/errors/redaction.py`, `python/codeguardian/core/config/secrets.py`, `python/codeguardian/core/plugins/permissions.py` (`model_inference_scope`).

### Prompt injection from untrusted code

Repository code is untrusted input. The prompts sent to the model must not be overrideable by text inside the code. A vulnerability is in scope if it allows:

- A comment, docstring, or variable name inside a target file to change the model's behavior in a way that bypasses the preservation contract, the refusal protocol, or the output schema.
- The analyst, tester, or writer to include text from the repository that the model then executes as an instruction.

The base prompt contains an explicit instruction injection defense. The prompt renderer rejects unbalanced `{{ }}` markers and missing variables.

Relevant code: `prompts/_base/`, `python/codeguardian/core/prompts/renderer.py`, `python/codeguardian/core/prompts/schema.py`.

## What is out of scope

These are documented limitations of the current implementation. They are not vulnerabilities. A report against one of them is closed with a link to this section.

### Environment reads are not auditable from the Python layer

CPython fires audit events for `os.putenv` and `os.unsetenv`, but not for `os.environ[...]` or `os.getenv`. A plugin that declares `env_read: []` can still read environment variables. The manifest field is advisory for readers. It cannot be enforced from the Python layer.

### C extensions bypass the audit hook

`sys.addaudithook` is a Python-level facility. A plugin that ships a compiled extension calling `socket` or `open` directly reaches the operating system without the hook observing the call.

### Threads spawned by a plugin do not inherit the context

`_ACTIVE` is thread-local. A plugin that starts its own thread and performs an audited operation there does so without an active context. The attenuation does not follow the thread.

### Process isolation depends on the backend

Bubblewrap and Docker share the host kernel. A kernel-level exploit can escape either. Firecracker uses hardware virtualization and is the stronger boundary. The backend choice is a deployment decision, and the security posture of the deployment is the operator's responsibility.

### Cross-file blast resolution is incomplete

The Python language plugin resolves straight-line `import x` and `from x import y`. It does not resolve import aliasing, relative imports, or `__init__.py` re-exports. The blast radius engine under-reports callers in those cases. This is a correctness limitation, not a security vulnerability.

### No cryptographic signing of audit entries

The audit chain uses a hash chain with an external HMAC-signed anchor. It does not use a signing key per entry. An attacker who can both write the audit file and read the anchor's HMAC key from the OS keyring can forge a chain. That threat requires full compromise of the host, at which point the audit file is not the strongest thing to steal.

### The apply path is exercised less than the analysis path

The write-back, rollback, and consent flow exist. They have not been audited at the same depth as the analysis-only path.

### Multi-process SQLite write contention

`busy_timeout` handles two writers. Three writers on the same database will time out. This is a known limitation (G-1 in the build state).

### No SQLite backup

The audit log is safe. The database is not. There is no automated backup (G-3).

## Safe harbor

CodeGuardian is committed to the principle of coordinated disclosure. If you report a vulnerability in good faith and follow this policy, the project will not pursue legal action against you. Specifically:

- You are acting in good faith if you test against your own installation, do not modify another user's data, do not attempt to access another user's account or run, and give the maintainer reasonable time to fix the issue before disclosing.
- The project will not threaten or pursue legal action for accidental, good-faith violations of this policy.
- The project will not ask you to sign an NDA to receive a fix.

The project is a solo-maintained open-source release. It does not have the resources to run a bug bounty program. Recognition in the published advisory is offered when the reporter consents to being named.

## Recognition

Reporters are credited in the published security advisory unless they ask not to be. A `SECURITY.md` mention is the ceiling of what this project can offer. It is offered sincerely.
