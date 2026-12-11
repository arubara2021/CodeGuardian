# Sandboxing Architecture

The execution of untrusted code is the most dangerous operation in an autonomous refactoring pipeline. A language model can be prompt-injected to generate malicious payloads, or it can inadvertently write infinite loops that consume host resources. CodeGuardian isolates all untrusted execution inside a dedicated, highly restricted sandbox.

This document provides a comprehensive technical deep dive into the sandboxing architecture. It covers the out-of-process daemon, the backend selector, the Bubblewrap isolation mechanics, resource quotas, network policies, and pre-flight safety enforcement.

## 1. The Out-of-Process Daemon (`rpcd`)

The sandbox is not managed by the Python engine directly. If it were, a malicious script executed inside the sandbox might exploit a vulnerability in the Python interpreter to compromise the host. To prevent this, CodeGuardian separates the sandbox manager into a standalone native Rust binary called `codeguardian-rpcd`.

### 1.1 The JSON-RPC Protocol

The `rpcd` daemon communicates with the Python engine over Standard Input and Output (stdio) using line-delimited JSON-RPC 2.0. The Python engine spawns the daemon as a subprocess and communicates with it through the `JSONRPCBridge`.

This architecture creates a strict trust boundary. The Python process sends a request like `sandbox.execute` with the command to run. The Rust daemon receives the JSON, parses it, performs the isolation, runs the command, and sends the stdout, stderr, and exit code back as a JSON response. The Python process never holds a handle to the operating system's process spawning APIs.

### 1.2 The Tokio Runtime

The `main.rs` file of the daemon initializes a multi-threaded Tokio runtime. The daemon registers seven core methods:

1. `sandbox.health`
2. `sandbox.create`
3. `sandbox.destroy`
4. `sandbox.execute`
5. `audit.write`
6. `audit.verify`
7. `audit.export`

All sandbox operations are asynchronous. The daemon uses `tokio::process::Command` to spawn the sandboxed processes, ensuring that a long-running command does not block the daemon from responding to other RPC calls.

## 2. The Backend Selector

CodeGuardian is designed to run on Linux, macOS, and Windows. However, the available isolation technologies differ by platform. The Python engine determines which backend to use via the `backend_selector.py` module.

### 2.1 Selection Logic

The selector returns a backend name, not an instance. This keeps it a pure function that is easy to test. The selection follows a strict hierarchy:

1. **Explicit Configuration:** If the operator set `sandbox_backend` in `config.toml` to a specific backend (like `docker`), the selector checks if it is implemented and available. If it is, that backend is used.
2. **Platform Defaults:** If the requested backend is `auto` or unavailable, the selector falls back to the platform default.
   - On Linux, it prefers `bubblewrap` and falls back to `docker`.
   - On macOS and Windows, it uses `docker`.
3. **Fail Closed:** If no implemented backend is available (for example, `bwrap` is not installed and the Docker daemon is not running), the selector raises a `SANDBOX_CREATE_FAILED` error. It does not silently fall back to running code on the host.

### 2.2 Stub Rejection

The system includes stubs for `seatbelt` (macOS) and `firecracker` (microVMs). The selector explicitly omits these from the auto-detection logic. Returning a stub backend on macOS would deny the user a working Docker fallback with no benefit. The stubs exist only to provide a clear "not implemented" error if a user explicitly configures them.

## 3. The Bubblewrap Backend

Bubblewrap (`bwrap`) is the default Linux backend. It is a small, setuid-free launcher that constructs a mount namespace, a PID namespace, and a network namespace for the child process. It relies on user namespaces to create an isolated environment without requiring root privileges.

### 3.1 The `bwrap` Invocation

When the Rust daemon receives a `sandbox.execute` request, the `BubblewrapBackend` builds the `bwrap` command. The command arguments are highly specific and enforce isolation at the kernel level.

```rust
let mut command = Command::new(&self.binary);
command.arg("--die-with-parent");
command.arg("--new-session");
command.arg("--unshare-pid");
command.arg("--unshare-ipc");
command.arg("--unshare-uts");
command.arg("--cap-drop").arg("ALL");
```

- `--die-with-parent`: Ensures the sandboxed process is killed if the `rpcd` daemon crashes or is terminated. This prevents orphaned processes from lingering.
- `--new-session`: Creates a new session ID, detaching the sandbox from the host's terminal.
- `--unshare-pid`, `--unshare-ipc`, `--unshare-uts`: Creates new namespaces for process IDs, inter-process communication, and UNIX time-sharing. The sandboxed process cannot see or interact with host processes.
- `--cap-drop ALL`: Drops all Linux capabilities. The process runs with the absolute minimum privileges, unable to mount filesystems, change network configurations, or load kernel modules.

### 3.2 The Mount Namespace

The filesystem isolation is the most critical component of the sandbox. The backend uses a specific sequence of mount commands to construct a minimal, read-only filesystem with a single writable directory.

```rust
command.arg("--ro-bind").arg("/").arg("/");
command.arg("--tmpfs").arg("/tmp");
command.arg("--bind").arg(&handle.working_dir).arg(&handle.working_dir);
command.arg("--proc").arg("/proc");
command.arg("--dev").arg("/dev");
```

1. `--ro-bind / /`: Mounts the host's root filesystem as read-only. The sandbox can read the Python interpreter, the system libraries, and the standard toolchain, but it cannot modify them.
2. `--tmpfs /tmp`: Mounts a temporary filesystem in memory at `/tmp`. This is required because many tools (including pytest and mypy) need a writable scratch space.
3. `--bind working_dir working_dir`: This is the only writable mount. The target clone directory is bound into the sandbox at the exact same path. The sandbox can read, write, and modify files in this directory, but nowhere else.
4. `--proc /proc` and `--dev /dev`: Mounts the standard process and device filesystems. These are required for the system to function, but they are constrained by the PID namespace.

**Mount Order:** The order of these arguments matters. If `--tmpfs /tmp` were applied after a `--bind` whose destination is under `/tmp`, the earlier bind would be shadowed and rendered invisible. The backend explicitly mounts the tmpfs first and the working directory second.

### 3.3 Environment Sanitization

By default, a child process inherits the environment variables of its parent. If the host has an activated virtual environment, that venv's `bin/` directory is prepended to `PATH`. If the host is running WSL (Windows Subsystem for Linux), Windows executables might be exposed through interop.

The backend uses `--clearenv` to strip the host environment completely. It then sets a minimal, deterministic environment:

```rust
command.arg("--clearenv");
command.arg("--setenv").arg("PATH").arg("/usr/local/bin:/usr/bin:/bin");
command.arg("--setenv").arg("HOME").arg("/tmp");
command.arg("--setenv").arg("LANG").arg("C.UTF-8");
command.arg("--setenv").arg("LC_ALL").arg("C.UTF-8");
command.arg("--setenv").arg("TERM").arg("dumb");
command.arg("--setenv").arg("TMPDIR").arg("/tmp");
```

This ensures that the code runs in a predictable, clean environment regardless of what the operator has configured on their host machine. After the minimal environment is set, any custom environment variables supplied by the `ExecutionRequest` are applied.

### 3.4 Execution and Timeouts

The `rpcd` daemon must enforce a strict wall-clock timeout on the sandboxed process. Without this, an infinite loop generated by an LLM could hang the daemon indefinitely.

Instead of relying on the Rust runtime to kill the process (which might leave orphaned children), the backend wraps the requested command inside the standard Linux `timeout` utility:

```rust
command.arg("timeout");
command.arg("--signal=TERM");
command.arg(format!("--kill-after={KILL_AFTER_SECONDS}s"));
command.arg(timeout_seconds.max(1).to_string());
```

The `timeout` utility runs inside the sandbox. When the time limit is reached, it sends a `SIGTERM` signal to the child process. The process is given a grace period (5 seconds) to clean up and exit gracefully. If it does not exit, `timeout` sends a `SIGKILL` to forcibly terminate it. This guarantees that the sandbox is always reclaimed.

## 4. Resource Quotas

Even with a timeout, a malicious or buggy process could attempt to exhaust the host's memory or spawn an infinite number of processes. The sandbox enforces strict quotas on three dimensions.

### 4.1 The Quota Structure

The `ResourceQuota` struct defines the limits:

```rust
pub struct ResourceQuota {
    pub memory_mb: u32,
    pub cpu_cores: u32,
    pub process_limit: u32,
}
```

The defaults are set conservatively: 1024 MB of memory, 2 CPU cores, and a maximum of 256 processes.

### 4.2 Validation Bounds

The `validate()` method ensures that no caller can request a quota that the host cannot physically honor.

- Memory is strictly limited between 64 MB and 64 GB.
- CPU cores are limited between 1 and 64.
- Process limits are bounded between 1 and 65,536.

If a caller requests a quota outside these bounds, the backend rejects the request with a `QuotaOutOfRange` error before the sandbox is even created. This prevents configuration errors from causing runtime failures.

## 5. Network Isolation

The network is the primary vector for data exfiltration. If a malicious script can reach the internet, it can steal the repository's source code or communicate with a command-and-control server.

The sandbox enforces a strict two-phase network model.

### 5.1 The Two Phases

The `NetworkPhase` enum defines the only two valid states:

```rust
pub enum NetworkPhase {
    DenyAll,
    AllowForDependencies,
}
```

1. **`DenyAll`:** This is the default state. The `bwrap` command includes the `--unshare-net` argument. The sandbox has no network interfaces and cannot route traffic.
2. **`AllowForDependencies`:** This state is used only during the dependency resolution phase (for example, when the pipeline needs to run `pip install` or `npm install`). The `--unshare-net` argument is omitted, allowing the package manager to reach the internet.

### 5.2 Runtime Enforcement

The Python engine controls the network state. When it requests a sandbox via `sandbox.create`, it sets the `network_enabled` flag based on the current pipeline phase.

However, the execution phase is always sealed. The `sandbox.execute` request does not include a mechanism to toggle the network. The network state is fixed at the time of creation. This prevents a malicious tool from re-enabling the network mid-execution.

## 6. The Policy Engine

Before the Python engine even contacts the `rpcd` daemon, the requested sandbox configuration must pass the Policy Engine. The Policy Engine enforces the safety ceiling configured by the operator.

### 6.1 The Sandbox Policy

The `SandboxPolicy` defines the maximum allowable resources and the permitted languages:

```rust
pub struct SandboxPolicy {
    pub max_quota: ResourceQuota,
    pub allowed_languages: Vec<String>,
}
```

### 6.2 Failing Closed

The `check_sandbox_spec` function validates the requested `SandboxSpec` against the policy.

```rust
if spec.quota.memory_mb > policy.max_quota.memory_mb {
    return Err(PolicyError::SandboxSpecRejected { ... });
}
```

The checks are performed in order: memory, CPU, process limit, and language.

A critical design choice is that the `allowed_languages` list is an allow-list, not a deny-list. If the list is empty, the policy denies every language. If an operator forgets to add a language to the list, the policy fails closed. It denies the request rather than silently allowing an unknown or unvetted language to run.

## 7. Defense in Depth

The sandboxing architecture does not rely on a single layer of defense. It employs a multi-layered approach:

1. **Policy Engine:** Rejects malformed or excessive requests before they reach the kernel.
2. **User Namespaces:** Isolates the process from the host's process tree and network.
3. **Capability Dropping:** Strips the process of all privileged Linux capabilities.
4. **Read-Only Mounts:** Prevents modifications to the host filesystem.
5. **Environment Stripping:** Eliminates injection vectors via inherited environment variables.
6. **Process Timeouts:** Ensures runaway processes are terminated.
7. **Resource Quotas:** Prevents denial-of-service attacks via memory or process exhaustion.

Even if an LLM is prompt-injected to generate a malicious payload, the sandbox ensures that the payload cannot escape the ephemeral clone directory or compromise the host. The blast radius of a sandbox failure is bounded to the single run.
