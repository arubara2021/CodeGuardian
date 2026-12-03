//! Unified daemon health, latest run projection, and workspace summary metrics.
//!
//! Online path queries `daemon.ping`, `run.list`, and `run.projection` over WebSocket JSON-RPC.
//! Offline path reads recorded runs directly from SQLite (`codeguardian.db`).

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Instant;

use anyhow::Result;
use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use crate::cli::{GlobalOpts, OutputMode, StatusArgs};
use crate::daemon::{inspect_daemon_health, read_lockfile, DaemonHealth};
use crate::local::audit::{verify_audit_chain, verify_audit_file};
use crate::local::recon::{git_changed_files, run_recon};
use crate::rpc::DaemonRpcClient;

/// Compact run projection summary surfaced by `cg status` and the Spatial HUD.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RunSummary {
    pub run_id: String,
    pub status: String,
    pub phase: Option<String>,
    pub directive: Option<String>,
    pub updated_at: Option<String>,
    pub audit_verified: bool,
}

/// Unified workspace, daemon, and run status snapshot.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StatusReport {
    pub repo_root: String,
    pub daemon: DaemonHealth,
    pub file_count: usize,
    pub symbol_count: usize,
    pub changed_files: usize,
    pub latest_run: Option<RunSummary>,
    pub recent_runs: Vec<RunSummary>,
    pub elapsed_ms: u64,
}

#[derive(Debug, Clone)]
struct SqliteRunRow {
    run_id: String,
    status: String,
    directive: Option<String>,
    started_at: String,
    finished_at: Option<String>,
    artifact_dir: String,
}

/// Resolve the most recent recorded run identifier from SQLite (`codeguardian.db`) if present.
#[allow(dead_code)]
pub fn resolve_latest_run_id(repo: &Path) -> Option<String> {
    let repo_root = fs::canonicalize(repo).unwrap_or_else(|_| repo.to_path_buf());
    for db_path in candidate_sqlite_paths(None, &repo_root) {
        if let Some(row) = query_sqlite_runs(&db_path, 1).into_iter().next() {
            return Some(row.run_id);
        }
    }
    None
}

/// Collect unified daemon health, workspace metrics, and latest run status.
pub async fn collect_status_report(args: &StatusArgs, opts: &GlobalOpts) -> StatusReport {
    let started = Instant::now();
    let repo_root = fs::canonicalize(&opts.repo).unwrap_or_else(|_| opts.repo.clone());
    let limit = opts.window_size.max(5);

    let mut daemon = inspect_daemon_health(opts).await;

    let scan_root = repo_root.clone();
    let (recon, changed) = tokio::task::spawn_blocking(move || {
        let index = run_recon(&scan_root);
        let modified = git_changed_files(&scan_root);
        (index, modified)
    })
    .await
    .unwrap_or_else(|_| (run_recon(&repo_root), git_changed_files(&repo_root)));

    let mut runs_by_id: BTreeMap<String, RunSummary> = BTreeMap::new();
    for run in discover_local_runs(opts, &repo_root, limit).await {
        runs_by_id.insert(run.run_id.clone(), run);
    }

    if let Some(ref requested_id) = args.run_id {
        if !runs_by_id.contains_key(requested_id) {
            if let Some(run) = load_single_sqlite_run(opts, &repo_root, requested_id).await {
                runs_by_id.insert(run.run_id.clone(), run);
            }
        }
    }

    if daemon.reachable && !opts.no_daemon {
        let lock_path = opts.resolved_lockfile();
        let token = daemon.token.clone().or_else(|| {
            read_lockfile(&lock_path).and_then(|lock| lock.bearer_token().map(ToString::to_string))
        });

        match DaemonRpcClient::connect_with_token(&daemon.ws_url, token.as_deref()).await {
            Ok(mut client) => {
                match client.ping().await {
                    Ok(ping_payload) => {
                        apply_ping_metadata(&mut daemon, &ping_payload);

                        if let Ok(list_payload) = client.list_runs(None, limit).await {
                            merge_rpc_runs(opts, &list_payload, &mut runs_by_id).await;
                        }

                        let target_run_id = args
                            .run_id
                            .clone()
                            .or_else(|| latest_run_id_from_map(&runs_by_id));

                        if let Some(ref run_id) = target_run_id {
                            if let Ok(proj_payload) = client.get_run_projection(run_id).await {
                                merge_rpc_runs(opts, &proj_payload, &mut runs_by_id).await;
                            }
                        }
                    }
                    Err(_) => {
                        daemon.reachable = false;
                    }
                }
                client.close().await;
            }
            Err(_) => {
                daemon.reachable = false;
            }
        }
    }

    let mut recent_runs: Vec<RunSummary> = runs_by_id.into_values().collect();
    recent_runs.sort_by(|a, b| {
        b.updated_at
            .cmp(&a.updated_at)
            .then_with(|| b.run_id.cmp(&a.run_id))
    });

    let latest_run = if let Some(ref requested_id) = args.run_id {
        recent_runs
            .iter()
            .find(|r| r.run_id == *requested_id)
            .cloned()
    } else {
        recent_runs.first().cloned()
    };

    recent_runs.truncate(opts.window_size.max(1));

    StatusReport {
        repo_root: repo_root.display().to_string(),
        daemon,
        file_count: recon.files.len(),
        symbol_count: recon.symbols.len(),
        changed_files: changed.len(),
        latest_run,
        recent_runs,
        elapsed_ms: started.elapsed().as_millis() as u64,
    }
}

/// Execute `cg status` and emit human, JSON, or quiet output.
pub async fn handle_status(args: &StatusArgs, opts: &GlobalOpts) -> Result<i32> {
    let report = collect_status_report(args, opts).await;
    let mode = opts.output_mode();

    match mode {
        OutputMode::Json | OutputMode::Sarif => {
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
        OutputMode::Quiet => {
            let daemon_state = if report.daemon.reachable {
                "online"
            } else {
                "standby"
            };
            let run_id = report
                .latest_run
                .as_ref()
                .map(|r| r.run_id.as_str())
                .unwrap_or("none");
            println!(
                "daemon={} files={} symbols={} changed={} latest_run={}",
                daemon_state, report.file_count, report.symbol_count, report.changed_files, run_id
            );
        }
        OutputMode::Human => {
            let daemon_state = if report.daemon.reachable {
                "ONLINE"
            } else if report.daemon.running {
                "STARTING"
            } else {
                "STANDBY"
            };
            let pid_label = report
                .daemon
                .pid
                .map(|p| format!("pid={p}"))
                .unwrap_or_else(|| "pid=-".to_string());

            println!("CodeGuardian Status ({}ms)", report.elapsed_ms);
            println!(
                "  Daemon:    {} ({} | {})",
                daemon_state, report.daemon.ws_url, pid_label
            );
            println!(
                "  Workspace: {} ({} files · {} symbols · {} modified)",
                report.repo_root, report.file_count, report.symbol_count, report.changed_files
            );

            if let Some(ref latest) = report.latest_run {
                let phase_str = latest.phase.as_deref().unwrap_or("-");
                let seal_str = if latest.audit_verified {
                    "SEALED"
                } else {
                    "UNVERIFIED"
                };
                println!(
                    "  Latest:    {} [status={} | phase={} | audit={}]",
                    latest.run_id, latest.status, phase_str, seal_str
                );
                if let Some(ref dir) = latest.directive {
                    println!("  Directive: {dir}");
                }
            } else {
                println!("  Latest:    none (no recorded runs yet)");
            }

            if report.recent_runs.len() > 1 {
                println!("\nRecent Runs:");
                for run in &report.recent_runs {
                    let seal_tag = if run.audit_verified {
                        "sealed"
                    } else {
                        "unverified"
                    };
                    println!(
                        "  • {:<24} {:<12} phase={:<14} audit={}",
                        run.run_id,
                        run.status,
                        run.phase.as_deref().unwrap_or("-"),
                        seal_tag
                    );
                }
            }
        }
    }

    Ok(0)
}

/// Discover recorded runs from SQLite (`codeguardian.db`) when offline or seeding RPC state.
pub async fn discover_local_runs(
    opts: &GlobalOpts,
    repo_root: &Path,
    limit: usize,
) -> Vec<RunSummary> {
    let mut rows_by_id: BTreeMap<String, SqliteRunRow> = BTreeMap::new();

    for db_path in candidate_sqlite_paths(Some(opts), repo_root) {
        for row in query_sqlite_runs(&db_path, limit) {
            rows_by_id.entry(row.run_id.clone()).or_insert(row);
        }
    }

    let mut rows: Vec<SqliteRunRow> = rows_by_id.into_values().collect();
    rows.sort_by(|a, b| {
        b.started_at
            .cmp(&a.started_at)
            .then_with(|| b.run_id.cmp(&a.run_id))
    });
    rows.truncate(limit);

    let mut summaries = Vec::with_capacity(rows.len());
    for row in rows {
        summaries.push(sqlite_row_to_summary(opts, row).await);
    }
    summaries
}

async fn load_single_sqlite_run(
    opts: &GlobalOpts,
    repo_root: &Path,
    run_id: &str,
) -> Option<RunSummary> {
    for db_path in candidate_sqlite_paths(Some(opts), repo_root) {
        if let Some(row) = query_single_sqlite_run(&db_path, run_id) {
            return Some(sqlite_row_to_summary(opts, row).await);
        }
    }
    None
}

async fn sqlite_row_to_summary(opts: &GlobalOpts, row: SqliteRunRow) -> RunSummary {
    let artifact_path = PathBuf::from(&row.artifact_dir);
    let phase = extract_phase_from_artifact_dir(&artifact_path);
    let updated_at = row.finished_at.or(Some(row.started_at));

    let audit_jsonl = artifact_path.join("audit.jsonl");
    let audit_verified = if audit_jsonl.is_file() {
        verify_audit_file(row.run_id.clone(), &audit_jsonl, Instant::now())
            .await
            .verified
    } else {
        verify_audit_chain(opts, Some(&row.run_id)).await.verified
    };

    RunSummary {
        run_id: row.run_id,
        status: row.status,
        phase,
        directive: row.directive.filter(|d| !d.trim().is_empty()),
        updated_at,
        audit_verified,
    }
}

/// Merge `run.list` and `run.projection` payloads into `runs_by_id`.
pub async fn merge_rpc_runs(
    opts: &GlobalOpts,
    payload: &Value,
    runs_by_id: &mut BTreeMap<String, RunSummary>,
) {
    let mut objects: Vec<&Map<String, Value>> = Vec::new();

    if let Some(arr) = payload.as_array() {
        for item in arr {
            if let Some(obj) = item.as_object() {
                objects.push(obj);
            }
        }
    } else if let Some(obj) = payload.as_object() {
        if let Some(runs) = obj.get("runs").and_then(Value::as_array) {
            for item in runs {
                if let Some(run_obj) = item.as_object() {
                    objects.push(run_obj);
                }
            }
        }
        if let Some(proj) = obj.get("projection").and_then(Value::as_object) {
            objects.push(proj);
        }
        if obj.contains_key("run_id") || obj.contains_key("id") {
            objects.push(obj);
        }
    }

    for obj in objects {
        if let Some(summary) = parse_rpc_run_obj(opts, obj, runs_by_id).await {
            runs_by_id.insert(summary.run_id.clone(), summary);
        }
    }
}

async fn parse_rpc_run_obj(
    opts: &GlobalOpts,
    obj: &Map<String, Value>,
    existing_runs: &BTreeMap<String, RunSummary>,
) -> Option<RunSummary> {
    let run_id = obj
        .get("run_id")
        .or_else(|| obj.get("id"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())?
        .to_string();

    let existing = existing_runs.get(&run_id);

    let status = obj
        .get("status")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
        .or_else(|| existing.map(|e| e.status.clone()))
        .unwrap_or_else(|| "unknown".to_string());

    let phase = extract_phase_from_rpc_obj(obj).or_else(|| existing.and_then(|e| e.phase.clone()));

    let directive = obj
        .get("directive")
        .or_else(|| obj.get("task"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
        .or_else(|| existing.and_then(|e| e.directive.clone()));

    let updated_at = obj
        .get("updated_at")
        .or_else(|| obj.get("finished_at"))
        .or_else(|| obj.get("started_at"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
        .or_else(|| existing.and_then(|e| e.updated_at.clone()));

    let audit_verified = if let Some(explicit) = obj.get("audit_verified").and_then(Value::as_bool)
    {
        explicit
    } else if let Some(prev) = existing {
        prev.audit_verified
    } else {
        verify_audit_chain(opts, Some(&run_id)).await.verified
    };

    Some(RunSummary {
        run_id,
        status,
        phase,
        directive,
        updated_at,
        audit_verified,
    })
}

fn extract_phase_from_rpc_obj(obj: &Map<String, Value>) -> Option<String> {
    for key in ["active_slot", "phase", "current_phase"] {
        if let Some(val) = obj
            .get(key)
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            return Some(val.to_string());
        }
    }

    let slots = obj.get("slots").and_then(Value::as_array)?;
    let active_or_last = slots
        .iter()
        .find(|s| s.get("status").and_then(Value::as_str) == Some("running"))
        .or_else(|| {
            slots.iter().rev().find(|s| {
                matches!(
                    s.get("status").and_then(Value::as_str),
                    Some("completed" | "failed" | "cancelled")
                )
            })
        })?;

    active_or_last
        .get("name")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
}

fn apply_ping_metadata(daemon: &mut DaemonHealth, ping_payload: &Value) {
    if daemon.pid.is_none() {
        daemon.pid = ping_payload
            .get("pid")
            .and_then(Value::as_u64)
            .map(|p| p as u32);
    }
    if daemon.version.is_none() {
        daemon.version = ping_payload
            .get("version")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|v| !v.is_empty())
            .map(ToString::to_string);
    }
}

fn latest_run_id_from_map(runs_by_id: &BTreeMap<String, RunSummary>) -> Option<String> {
    runs_by_id
        .values()
        .max_by(|a, b| {
            a.updated_at
                .cmp(&b.updated_at)
                .then_with(|| a.run_id.cmp(&b.run_id))
        })
        .map(|r| r.run_id.clone())
}

fn candidate_sqlite_paths(opts: Option<&GlobalOpts>, repo_root: &Path) -> Vec<PathBuf> {
    let mut paths = Vec::new();
    if let Some(o) = opts {
        paths.push(o.resolved_db_path());
    }
    let repo_db = repo_root.join(".codeguardian/codeguardian.db");
    if !paths.contains(&repo_db) {
        paths.push(repo_db);
    }
    let global_db = GlobalOpts::codeguardian_home().join("codeguardian.db");
    if !paths.contains(&global_db) {
        paths.push(global_db);
    }
    paths
}

fn open_sqlite_readonly(db_path: &Path) -> Option<Connection> {
    if !db_path.is_file() {
        return None;
    }
    Connection::open_with_flags(
        db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .ok()
}

fn query_sqlite_runs(db_path: &Path, limit: usize) -> Vec<SqliteRunRow> {
    let Some(conn) = open_sqlite_readonly(db_path) else {
        return Vec::new();
    };

    let Ok(mut stmt) = conn.prepare(
        "SELECT run_id, COALESCE(status, 'recorded'), directive, started_at, finished_at, artifact_dir \
         FROM runs \
         ORDER BY started_at DESC, rowid DESC \
         LIMIT ?1",
    ) else {
        return Vec::new();
    };

    let Ok(iter) = stmt.query_map([limit as i64], |row| {
        Ok(SqliteRunRow {
            run_id: row.get(0)?,
            status: row.get(1)?,
            directive: row.get(2)?,
            started_at: row.get(3)?,
            finished_at: row.get(4)?,
            artifact_dir: row.get(5)?,
        })
    }) else {
        return Vec::new();
    };

    iter.flatten().collect()
}

fn query_single_sqlite_run(db_path: &Path, run_id: &str) -> Option<SqliteRunRow> {
    let conn = open_sqlite_readonly(db_path)?;
    let mut stmt = conn
        .prepare(
            "SELECT run_id, COALESCE(status, 'recorded'), directive, started_at, finished_at, artifact_dir \
             FROM runs \
             WHERE run_id = ?1 \
             LIMIT 1",
        )
        .ok()?;

    stmt.query_row([run_id], |row| {
        Ok(SqliteRunRow {
            run_id: row.get(0)?,
            status: row.get(1)?,
            directive: row.get(2)?,
            started_at: row.get(3)?,
            finished_at: row.get(4)?,
            artifact_dir: row.get(5)?,
        })
    })
    .optional()
    .ok()
    .flatten()
}

fn extract_phase_from_artifact_dir(artifact_dir: &Path) -> Option<String> {
    let proj_path = artifact_dir.join("projection.json");
    let raw = fs::read_to_string(proj_path).ok()?;
    let val = serde_json::from_str::<Value>(&raw).ok()?;
    let obj = val.as_object()?;
    extract_phase_from_rpc_obj(obj)
}

#[cfg(test)]
mod tests {
    use super::*;
    use clap::Parser;
    use serde_json::json;

    fn test_opts(repo: &Path, db_path: &Path) -> GlobalOpts {
        let mut cli = crate::cli::Cli::try_parse_from(["cg"]).expect("default cli");
        cli.global.repo = repo.to_path_buf();
        cli.global.db_path = Some(db_path.to_path_buf());
        cli.global.lockfile = Some(repo.join(".codeguardian/missing-daemon.json"));
        cli.global.no_daemon = true;
        cli.global
    }

    static HOME_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    struct HomeGuard {
        _guard: std::sync::MutexGuard<'static, ()>,
    }
    impl Drop for HomeGuard {
        fn drop(&mut self) {
            std::env::remove_var("CODEGUARDIAN_HOME");
        }
    }

    fn isolate_home(dir: &Path) -> HomeGuard {
        let guard = HOME_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        std::env::set_var("CODEGUARDIAN_HOME", dir);
        HomeGuard { _guard: guard }
    }

    #[tokio::test]
    async fn discovers_offline_runs_from_sqlite_codeguardian_db() {
        let dir = std::env::temp_dir().join(format!("cg-status-sqlite-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        let _home_guard = isolate_home(&dir);
        let db_path = dir.join("codeguardian.db");

        {
            let conn = Connection::open(&db_path).expect("open sqlite");
            conn.execute_batch(
                "CREATE TABLE runs (
                    run_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    commit_hash TEXT NOT NULL,
                    target_path TEXT,
                    mode TEXT,
                    directive TEXT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT,
                    artifact_dir TEXT NOT NULL
                );
                INSERT INTO runs VALUES (
                    'run-001', 'repo-1', 'abc123', NULL, 'greenfield',
                    'Audit auth handler', '2026-11-27T09:00:00Z', '2026-11-27T09:01:00Z',
                    'success', '/tmp/nonexistent-artifacts-1'
                );
                INSERT INTO runs VALUES (
                    'run-002', 'repo-1', 'def456', NULL, 'greenfield',
                    'Fix SQL injection', '2026-11-27T10:00:00Z', NULL,
                    'paused', '/tmp/nonexistent-artifacts-2'
                );",
            )
            .expect("seed sqlite runs");
        }

        let opts = test_opts(&dir, &db_path);
        let runs = discover_local_runs(&opts, &dir, 10).await;
        assert_eq!(runs.len(), 2);
        assert_eq!(runs[0].run_id, "run-002");
        assert_eq!(runs[0].status, "paused");
        assert_eq!(runs[0].directive.as_deref(), Some("Fix SQL injection"));
        assert_eq!(runs[1].run_id, "run-001");
        assert_eq!(runs[1].status, "success");

        let _ = fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn merges_run_list_and_run_projection_rpc_payloads() {
        let dir = std::env::temp_dir().join(format!("cg-status-rpc-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        let _home_guard = isolate_home(&dir);
        let opts = test_opts(&dir, &dir.join("missing.db"));

        let mut runs_by_id = BTreeMap::new();
        let list_payload = json!({
            "runs": [
                {
                    "run_id": "run-live-1",
                    "status": "running",
                    "directive": "Refactor parser",
                    "updated_at": "2026-11-27T11:00:00Z",
                    "audit_verified": true
                }
            ]
        });
        merge_rpc_runs(&opts, &list_payload, &mut runs_by_id).await;

        let proj_payload = json!({
            "projection": {
                "run_id": "run-live-1",
                "status": "running",
                "active_slot": "sandbox_verify",
                "slots": [
                    { "name": "recon", "status": "completed" },
                    { "name": "sandbox_verify", "status": "running" }
                ]
            }
        });
        merge_rpc_runs(&opts, &proj_payload, &mut runs_by_id).await;

        let summary = runs_by_id.get("run-live-1").expect("merged run summary");
        assert_eq!(summary.status, "running");
        assert_eq!(summary.phase.as_deref(), Some("sandbox_verify"));
        assert_eq!(summary.directive.as_deref(), Some("Refactor parser"));
        assert!(summary.audit_verified);

        let _ = fs::remove_dir_all(&dir);
    }
}
