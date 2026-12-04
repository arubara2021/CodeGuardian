//! Daemon lockfile discovery, health probing, lifecycle control, and detached Python auto-spawn.

use std::fs::{self, OpenOptions};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::net::TcpStream;
use tokio::time::{sleep, timeout};

use crate::cli::{DaemonAction, GlobalOpts, OutputMode};
use crate::rpc::DaemonRpcClient;

const DEFAULT_RPC_PATH: &str = "/rpc";
const TCP_PROBE_TIMEOUT: Duration = Duration::from_millis(1_000);
/// Default startup-readiness budget. A cold Python start on a Windows-mounted
/// filesystem can exceed ten seconds; operators raise this with
/// `CODEGUARDIAN_DAEMON_READY_TIMEOUT_S` without rebuilding.
const SPAWN_READY_TIMEOUT: Duration = Duration::from_secs(60);
const LOCKFILE_SYNC_TIMEOUT: Duration = Duration::from_secs(5);
const SHUTDOWN_GRACE_TIMEOUT: Duration = Duration::from_secs(4);

// Lockfile Schema & Endpoint Resolution

/// Metadata persisted in `~/.codeguardian/daemon.json` by the single-writer daemon.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DaemonLockfile {
    pub pid: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host: Option<String>,
    pub port: u16,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ws_url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub token: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub repo_root: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub started_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
}

impl DaemonLockfile {
    /// Resolve the bind host from explicit `host`, falling back to `ws_url` or `fallback_host`.
    pub fn resolved_host(&self, fallback_host: &str) -> String {
        if let Some(host) = self
            .host
            .as_deref()
            .map(str::trim)
            .filter(|h| !h.is_empty())
        {
            return host.to_string();
        }

        if let Some(url) = self.ws_url.as_deref() {
            if let Some(parsed_host) = extract_host_from_ws_url(url) {
                return parsed_host;
            }
        }

        fallback_host.to_string()
    }

    /// Return the WebSocket RPC endpoint URL (defaulting to `ws://{host}:{port}/rpc`).
    pub fn endpoint_url(&self) -> String {
        if let Some(raw_url) = self
            .ws_url
            .as_deref()
            .map(str::trim)
            .filter(|u| !u.is_empty())
        {
            return ensure_rpc_path(raw_url);
        }

        let host = self.resolved_host("127.0.0.1");
        format!("ws://{host}:{}{DEFAULT_RPC_PATH}", self.port)
    }

    /// Return the trimmed non-empty bearer authentication token, if present.
    pub fn bearer_token(&self) -> Option<&str> {
        self.token
            .as_deref()
            .map(str::trim)
            .filter(|t| !t.is_empty())
    }
}

/// Extract the host (including brackets for IPv6 literals) from a `ws://` or `wss://` URL.
fn extract_host_from_ws_url(ws_url: &str) -> Option<String> {
    let trimmed = ws_url.trim();
    let without_scheme = trimmed
        .strip_prefix("ws://")
        .or_else(|| trimmed.strip_prefix("wss://"))
        .or_else(|| {
            let (_, rest) = trimmed.split_once("://")?;
            Some(rest)
        })?;

    let authority = without_scheme
        .split(['/', '?', '#'])
        .next()
        .unwrap_or("")
        .trim();
    if authority.is_empty() {
        return None;
    }

    let host_port = authority
        .rsplit_once('@')
        .map(|(_, hp)| hp)
        .unwrap_or(authority);

    if host_port.starts_with('[') {
        let end_bracket = host_port.find(']')?;
        let ipv6_host = &host_port[..=end_bracket];
        return (!ipv6_host.is_empty()).then(|| ipv6_host.to_string());
    }

    let host = host_port.split(':').next().unwrap_or("").trim();
    (!host.is_empty()).then(|| host.to_string())
}

/// Ensure a WebSocket endpoint URL carries the `/rpc` path when no explicit path is set.
fn ensure_rpc_path(raw_url: &str) -> String {
    let trimmed = raw_url.trim();
    let Some((scheme, rest)) = trimmed.split_once("://") else {
        return trimmed.to_string();
    };

    let (base, suffix) = match rest.find(['?', '#']) {
        Some(idx) => (&rest[..idx], &rest[idx..]),
        None => (rest, ""),
    };

    let normalized_base = match base.find('/') {
        Some(slash_idx) => {
            let (authority, path) = base.split_at(slash_idx);
            if path.is_empty() || path == "/" {
                format!("{authority}{DEFAULT_RPC_PATH}")
            } else {
                base.to_string()
            }
        }
        None => format!("{base}{DEFAULT_RPC_PATH}"),
    };

    format!("{scheme}://{normalized_base}{suffix}")
}

/// Read and parse the daemon discovery lockfile if it exists on disk.
pub fn read_lockfile(path: &Path) -> Option<DaemonLockfile> {
    let raw = fs::read_to_string(path).ok()?;
    serde_json::from_str::<DaemonLockfile>(&raw).ok()
}

/// Write a lockfile atomically to disk.
#[allow(dead_code)]
pub fn write_lockfile(path: &Path, lock: &DaemonLockfile) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .with_context(|| format!("failed to create lockfile directory {}", parent.display()))?;
    }
    let tmp = path.with_extension(format!("{}.tmp", std::process::id()));
    let body = serde_json::to_string_pretty(lock)?;
    fs::write(&tmp, body)?;
    fs::rename(&tmp, path)?;
    Ok(())
}

/// Remove a stale lockfile if present.
pub fn remove_lockfile(path: &Path) {
    let _ = fs::remove_file(path);
}

// Health Inspection & Probing

/// Snapshot of daemon health combining lockfile state, OS process liveness, and TCP/RPC reachability.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DaemonHealth {
    pub running: bool,
    pub reachable: bool,
    pub pid: Option<u32>,
    pub host: String,
    pub port: u16,
    pub ws_url: String,
    #[serde(default, skip_serializing)]
    pub token: Option<String>,
    pub lockfile_path: String,
    pub stale_lockfile: bool,
    pub version: Option<String>,
}

/// Check whether a process ID is currently alive on the host OS.
pub fn is_pid_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }

    #[cfg(target_os = "linux")]
    {
        if Path::new(&format!("/proc/{pid}")).exists() {
            return true;
        }
    }

    #[cfg(unix)]
    {
        Command::new("kill")
            .args(["-0", &pid.to_string()])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map(|status| status.success())
            .unwrap_or(false)
    }

    #[cfg(windows)]
    {
        Command::new("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH"])
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .output()
            .map(|out| String::from_utf8_lossy(&out.stdout).contains(&pid.to_string()))
            .unwrap_or(false)
    }
}

/// Probe whether `host:port` accepts a TCP connection within `connect_timeout`.
pub async fn probe_tcp(host: &str, port: u16, connect_timeout: Duration) -> bool {
    let addr = format!("{host}:{port}");
    timeout(connect_timeout, TcpStream::connect(&addr))
        .await
        .map(|res| res.is_ok())
        .unwrap_or(false)
}

/// Inspect daemon health from lockfile metadata and live TCP/WebSocket reachability.
pub async fn inspect_daemon_health(opts: &GlobalOpts) -> DaemonHealth {
    let lock_path = opts.resolved_lockfile();
    let lock = read_lockfile(&lock_path);

    let (pid, host, port, ws_url, token, pid_alive, version) = match lock {
        Some(info) => {
            let alive = is_pid_alive(info.pid);
            let resolved_host = info.resolved_host(&opts.host);
            let endpoint = info.endpoint_url();
            let bearer = info.bearer_token().map(ToString::to_string);
            (
                Some(info.pid),
                resolved_host,
                info.port,
                endpoint,
                bearer,
                alive,
                info.version,
            )
        }
        None => (
            None,
            opts.host.clone(),
            opts.port,
            ensure_rpc_path(&opts.daemon_ws_url()),
            None,
            false,
            None,
        ),
    };

    let reachable = probe_tcp(&host, port, TCP_PROBE_TIMEOUT).await;
    let stale_lockfile = pid.is_some() && !pid_alive && !reachable;

    DaemonHealth {
        running: pid_alive || (pid.is_some() && reachable),
        reachable,
        pid,
        host,
        port,
        ws_url,
        token,
        lockfile_path: lock_path.display().to_string(),
        stale_lockfile,
        version,
    }
}

// Python Environment & Detached Daemon Lifecycle

/// Locate the Python interpreter to launch the headless CodeGuardian daemon.
pub fn resolve_python_executable(repo_root: &Path) -> PathBuf {
    let mut candidates = Vec::new();

    for ancestor in repo_root.ancestors() {
        #[cfg(unix)]
        {
            candidates.push(ancestor.join(".venv/bin/python"));
            candidates.push(ancestor.join("venv/bin/python"));
        }
        #[cfg(windows)]
        {
            candidates.push(ancestor.join(".venv/Scripts/python.exe"));
            candidates.push(ancestor.join("venv/Scripts/python.exe"));
        }
    }

    if let Ok(venv) = std::env::var("VIRTUAL_ENV") {
        let venv_path = PathBuf::from(venv);
        #[cfg(unix)]
        candidates.push(venv_path.join("bin/python"));
        #[cfg(windows)]
        candidates.push(venv_path.join("Scripts/python.exe"));
    }

    for candidate in candidates {
        if candidate.is_file() {
            return candidate;
        }
    }

    #[cfg(unix)]
    {
        PathBuf::from("python3")
    }
    #[cfg(windows)]
    {
        PathBuf::from("python")
    }
}

/// Resolve the `python/` source directory if running inside a source checkout.
fn resolve_python_src_dir(repo_root: &Path) -> Option<PathBuf> {
    for ancestor in repo_root.ancestors() {
        let pkg_dir = ancestor.join("python/codeguardian");
        if pkg_dir.is_dir() {
            return Some(ancestor.join("python"));
        }
    }
    None
}

/// Resolve the daemon log file path (`~/.codeguardian/daemon.log`).
pub fn daemon_log_path() -> PathBuf {
    GlobalOpts::codeguardian_home().join("daemon.log")
}

/// Build the `python -m codeguardian.cli.daemon` command for background or foreground execution.
fn build_daemon_command(
    opts: &GlobalOpts,
    repo_root: &Path,
    lock_path: &Path,
    db_path: &Path,
    auto_spawned: bool,
    persistent: bool,
) -> Command {
    let python_bin = resolve_python_executable(repo_root);
    let mut cmd = Command::new(&python_bin);
    cmd.args([
        "-m",
        "codeguardian.cli.daemon",
        "--host",
        &opts.host,
        "--port",
        &opts.port.to_string(),
        "--repo",
        &repo_root.display().to_string(),
        "--lockfile",
        &lock_path.display().to_string(),
        "--db-path",
        &db_path.display().to_string(),
    ])
    .current_dir(repo_root);
    // An explicitly started or restarted daemon is persistent: only implicit
    // auto-spawns carry the idle watchdog, so `cg daemon start` survives an
    // idle terminal instead of exiting after five minutes.
    if auto_spawned && !persistent {
        cmd.args(["--auto-spawned", "--idle-timeout", "300"]);
    }

    if let Some(py_src) = resolve_python_src_dir(repo_root) {
        let sep = if cfg!(windows) { ";" } else { ":" };
        let existing = std::env::var("PYTHONPATH").unwrap_or_default();
        let merged = if existing.is_empty() {
            py_src.display().to_string()
        } else {
            format!("{}{sep}{existing}", py_src.display())
        };
        cmd.env("PYTHONPATH", merged);
    }

    cmd
}

/// Resolve the startup-readiness budget, honoring `CODEGUARDIAN_DAEMON_READY_TIMEOUT_S`.
fn daemon_ready_timeout() -> Duration {
    std::env::var("CODEGUARDIAN_DAEMON_READY_TIMEOUT_S")
        .ok()
        .and_then(|raw| raw.trim().parse::<u64>().ok())
        .filter(|secs| *secs > 0)
        .map(Duration::from_secs)
        .unwrap_or(SPAWN_READY_TIMEOUT)
}

/// True once the spawned child has exited (reaped) or is no longer alive.
fn spawned_child_exited(child: &mut std::process::Child) -> bool {
    match child.try_wait() {
        Ok(Some(_)) => true,
        Ok(None) | Err(_) => !is_pid_alive(child.id()),
    }
}

/// Spawn the headless Python WebSocket daemon detached in the background and wait for readiness.
///
/// `persistent` marks an explicit operator `start`/`restart`; such a daemon
/// never carries the idle watchdog. Implicit RPC auto-spawns pass `false`.
/// Readiness adopts whichever live daemon owns the lockfile, so a slow or
/// already-booting daemon is never raced by a second spawn.
pub async fn ensure_daemon_running(opts: &GlobalOpts, persistent: bool) -> Result<DaemonHealth> {
    let current = inspect_daemon_health(opts).await;
    if current.running && current.reachable {
        return Ok(current);
    }
    let lock_path = opts.resolved_lockfile();
    if current.stale_lockfile {
        remove_lockfile(&lock_path);
    }
    // A live lockfile owner that is still booting is adopted, not duplicated.
    if let Some(lock) = read_lockfile(&lock_path) {
        if lock.bearer_token().is_some() && is_pid_alive(lock.pid) {
            let host = lock.resolved_host(&opts.host);
            let deadline = Instant::now() + daemon_ready_timeout();
            while Instant::now() < deadline {
                if probe_tcp(&host, lock.port, Duration::from_millis(300)).await {
                    return Ok(inspect_daemon_health(opts).await);
                }
                sleep(Duration::from_millis(120)).await;
            }
            let tail = read_log_tail(&daemon_log_path(), 15);
            bail!(
                "Daemon pid {} owns {} but did not become reachable on {}:{}.\nRecent log:\n{tail}",
                lock.pid,
                lock_path.display(),
                host,
                lock.port
            );
        }
    }

    // A live lockfile owner is adopted, never duplicated. A bare TCP listener
    // without a lockfile is a foreign process, not our daemon.
    if let Some(lock) = read_lockfile(&lock_path) {
        if lock.bearer_token().is_some() && is_pid_alive(lock.pid) {
            let host = lock.resolved_host(&opts.host);
            let deadline = Instant::now() + daemon_ready_timeout();
            while Instant::now() < deadline {
                if probe_tcp(&host, lock.port, Duration::from_millis(300)).await {
                    return Ok(inspect_daemon_health(opts).await);
                }
                sleep(Duration::from_millis(120)).await;
            }
            let tail = read_log_tail(&daemon_log_path(), 15);
            bail!(
                "Daemon pid {} owns {} but did not become reachable on {}:{}.
Recent log:
{tail}",
                lock.pid,
                lock_path.display(),
                host,
                lock.port
            );
        }
    }
    if probe_tcp(&opts.host, opts.port, Duration::from_millis(300)).await {
        bail!(
            "port {}:{} is already in use by another process (no CodeGuardian lockfile at {}); stop that process or pass --port",
            opts.host,
            opts.port,
            lock_path.display()
        );
    }
    let repo_root = fs::canonicalize(&opts.repo).unwrap_or_else(|_| opts.repo.clone());
    let db_path = opts.resolved_db_path();
    let log_path = daemon_log_path();

    if let Some(parent) = log_path.parent() {
        fs::create_dir_all(parent)?;
    }

    let log_file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log_path)
        .with_context(|| format!("failed to open daemon log {}", log_path.display()))?;
    let err_file = log_file.try_clone()?;

    let mut cmd = build_daemon_command(opts, &repo_root, &lock_path, &db_path, true, persistent);
    cmd.stdin(Stdio::null())
        .stdout(Stdio::from(log_file))
        .stderr(Stdio::from(err_file));

    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        unsafe {
            cmd.pre_exec(|| {
                // Detach from controlling terminal so closing the shell keeps daemon alive.
                let _ = libc_setsid();
                Ok(())
            });
        }
    }

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const DETACHED_PROCESS: u32 = 0x0000_0008;
        const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
        cmd.creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP);
    }

    let mut child = cmd.spawn().with_context(|| {
        format!(
            "failed to spawn Python daemon using `{}` (see {})",
            resolve_python_executable(&repo_root).display(),
            log_path.display()
        )
    })?;

    let spawned_pid = child.id();
    let deadline = Instant::now() + daemon_ready_timeout();
    let mut exit_grace: Option<Instant> = None;
    loop {
        if let Some(lock) = read_lockfile(&lock_path) {
            if lock.bearer_token().is_some() && is_pid_alive(lock.pid) {
                let host = lock.resolved_host(&opts.host);
                if probe_tcp(&host, lock.port, Duration::from_millis(300)).await {
                    return Ok(inspect_daemon_health(opts).await);
                }
            }
        }
        if spawned_child_exited(&mut child) {
            let grace = *exit_grace.get_or_insert_with(|| Instant::now() + LOCKFILE_SYNC_TIMEOUT);
            if Instant::now() >= grace {
                let tail = read_log_tail(&log_path, 20);
                bail!(
                    "Python daemon (pid {spawned_pid}) exited before becoming ready.
Recent log ({}):
{tail}",
                    log_path.display()
                );
            }
        }
        if Instant::now() >= deadline {
            let tail = read_log_tail(&log_path, 20);
            bail!(
                "Timed out waiting for daemon on {}:{} after {}s. Set CODEGUARDIAN_DAEMON_READY_TIMEOUT_S to raise the budget.
Recent log ({}):
{tail}",
                opts.host,
                opts.port,
                daemon_ready_timeout().as_secs(),
                log_path.display()
            );
        }
        sleep(Duration::from_millis(120)).await;
    }
}

#[cfg(unix)]
unsafe fn libc_setsid() -> i32 {
    extern "C" {
        fn setsid() -> i32;
    }
    setsid()
}

/// Gracefully stop the running background daemon via authenticated JSON-RPC shutdown
/// followed by OS signal fallback.
pub async fn stop_daemon(opts: &GlobalOpts) -> Result<bool> {
    let health = inspect_daemon_health(opts).await;
    let lock_path = opts.resolved_lockfile();

    if !health.running {
        remove_lockfile(&lock_path);
        return Ok(false);
    }

    let bearer_token = health.token.clone().or_else(|| {
        read_lockfile(&lock_path).and_then(|lock| lock.bearer_token().map(ToString::to_string))
    });

    if health.reachable {
        if let Ok(mut client) =
            DaemonRpcClient::connect_with_token(&health.ws_url, bearer_token.as_deref()).await
        {
            let _ = client.call("daemon.shutdown", json!({})).await;
            client.close().await;
        }

        let deadline = Instant::now() + SHUTDOWN_GRACE_TIMEOUT;
        while Instant::now() < deadline {
            if !probe_tcp(&health.host, health.port, Duration::from_millis(120)).await {
                remove_lockfile(&lock_path);
                return Ok(true);
            }
            sleep(Duration::from_millis(100)).await;
        }
    }

    if let Some(pid) = health.pid {
        if is_pid_alive(pid) {
            terminate_process(pid);
        }
    }

    remove_lockfile(&lock_path);
    Ok(true)
}

fn terminate_process(pid: u32) {
    #[cfg(unix)]
    {
        let _ = Command::new("kill")
            .args(["-TERM", &pid.to_string()])
            .status();
    }
    #[cfg(windows)]
    {
        let _ = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/F"])
            .status();
    }
}

/// Read the last `max_lines` lines from the daemon log file.
pub fn read_log_tail(path: &Path, max_lines: usize) -> String {
    let Ok(content) = fs::read_to_string(path) else {
        return format!("(no daemon log found at {})", path.display());
    };
    let lines: Vec<&str> = content.lines().collect();
    let start = lines.len().saturating_sub(max_lines);
    lines[start..].join("\n")
}

// CLI Subcommand Handler & Output Formatting

/// Execute `cg daemon <action>` and emit human or JSON output.
pub async fn handle_daemon_command(action: &DaemonAction, opts: &GlobalOpts) -> Result<i32> {
    let mode = opts.output_mode();

    match action {
        DaemonAction::Start { foreground } => {
            if *foreground {
                let repo_root = fs::canonicalize(&opts.repo).unwrap_or_else(|_| opts.repo.clone());
                let lock_path = opts.resolved_lockfile();
                let db_path = opts.resolved_db_path();
                let mut cmd =
                    build_daemon_command(opts, &repo_root, &lock_path, &db_path, false, true);
                let status = cmd.status()?;
                return Ok(status.code().unwrap_or(1));
            }

            let health = ensure_daemon_running(opts, true).await?;
            emit_daemon_health(&health, mode, "Daemon online");
            Ok(0)
        }
        DaemonAction::Stop => {
            let stopped = stop_daemon(opts).await?;
            if mode == OutputMode::Json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&json!({ "stopped": stopped }))?
                );
            } else if stopped {
                println!("Stopped CodeGuardian daemon.");
            } else {
                println!("CodeGuardian daemon is not running.");
            }
            Ok(0)
        }
        DaemonAction::Restart => {
            let _ = stop_daemon(opts).await?;
            let health = ensure_daemon_running(opts, true).await?;
            emit_daemon_health(&health, mode, "Daemon restarted");
            Ok(0)
        }
        DaemonAction::Status => {
            let health = inspect_daemon_health(opts).await;
            emit_daemon_health(&health, mode, "Daemon status");
            Ok(if health.running && health.reachable {
                0
            } else {
                1
            })
        }
        DaemonAction::Logs { lines } => {
            let path = daemon_log_path();
            let tail = read_log_tail(&path, *lines);
            if mode == OutputMode::Json {
                let payload: Value = json!({
                    "log_path": path.display().to_string(),
                    "lines": tail.lines().collect::<Vec<_>>(),
                });
                println!("{}", serde_json::to_string_pretty(&payload)?);
            } else {
                println!("{tail}");
            }
            Ok(0)
        }
    }
}

fn emit_daemon_health(health: &DaemonHealth, mode: OutputMode, label: &str) {
    if mode == OutputMode::Json {
        if let Ok(pretty) = serde_json::to_string_pretty(health) {
            println!("{pretty}");
        }
        return;
    }
    if mode == OutputMode::Quiet {
        println!(
            "{}",
            if health.reachable {
                "online"
            } else {
                "standby"
            }
        );
        return;
    }

    let state_str = if health.reachable {
        "ONLINE"
    } else if health.running {
        "STARTING"
    } else {
        "STANDBY"
    };
    let pid_str = health
        .pid
        .map(|p| p.to_string())
        .unwrap_or_else(|| "-".to_string());
    println!(
        "{label}: {state_str} | endpoint={} | pid={} | lockfile={}",
        health.ws_url, pid_str, health.lockfile_path
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lockfile_derives_host_and_rpc_endpoint_when_host_omitted() {
        let json_payload = r#"{
            "pid": 4242,
            "port": 48910,
            "ws_url": "ws://127.0.0.1:48910/rpc",
            "token": "deadbeefcafebabe",
            "started_at": "2026-11-27T00:00:00Z",
            "version": "0.1.0"
        }"#;

        let lock: DaemonLockfile = serde_json::from_str(json_payload).expect("valid lockfile JSON");
        assert!(lock.host.is_none());
        assert_eq!(lock.resolved_host("localhost"), "127.0.0.1");
        assert_eq!(lock.endpoint_url(), "ws://127.0.0.1:48910/rpc");
        assert_eq!(lock.bearer_token(), Some("deadbeefcafebabe"));
    }

    #[test]
    fn lockfile_normalizes_missing_rpc_path_and_ipv6_hosts() {
        let lock = DaemonLockfile {
            pid: 99,
            host: None,
            port: 49000,
            ws_url: Some("ws://[::1]:49000".to_string()),
            token: Some("  secret-token  ".to_string()),
            repo_root: None,
            started_at: None,
            version: None,
        };

        assert_eq!(lock.resolved_host("127.0.0.1"), "[::1]");
        assert_eq!(lock.endpoint_url(), "ws://[::1]:49000/rpc");
        assert_eq!(lock.bearer_token(), Some("secret-token"));
    }
}
