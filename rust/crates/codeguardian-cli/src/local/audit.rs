//! Thin CLI adapter for cryptographic SHA-256 audit hash-chain verification.
//!
//! Delegates JSONL verification to `codeguardian_audit::verify_chain` and queries
//! the daemon's `audit.verify` RPC endpoint when a run's audit trail resides in SQLite.

use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Instant, SystemTime};

use anyhow::Result;
use codeguardian_audit::{verify_chain, AuditEntry, ChainError, GENESIS};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::cli::{AuditArgs, GlobalOpts, OutputMode};
use crate::daemon::{inspect_daemon_health, read_lockfile};
use crate::rpc::DaemonRpcClient;

/// Single integrity violation reported during audit chain verification.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuditViolation {
    pub line: usize,
    pub code: String,
    pub message: String,
}

/// Complete verification outcome for a run's SHA-256 audit log.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuditVerificationReport {
    pub run_id: String,
    pub audit_path: Option<String>,
    pub verified: bool,
    pub entry_count: usize,
    pub genesis_hash: Option<String>,
    pub tip_hash: Option<String>,
    pub violations: Vec<AuditViolation>,
    pub elapsed_ms: u64,
}

/// Verify the audit log on disk using `codeguardian_audit::verify_chain`.
pub async fn verify_audit_file(
    run_id: String,
    audit_path: &Path,
    started: Instant,
) -> AuditVerificationReport {
    let path_display = audit_path.display().to_string();

    match verify_chain(audit_path).await {
        Ok(summary) => {
            if summary.entries_checked == 0 {
                return AuditVerificationReport {
                    run_id,
                    audit_path: Some(path_display),
                    verified: false,
                    entry_count: 0,
                    genesis_hash: None,
                    tip_hash: None,
                    violations: vec![AuditViolation {
                        line: 0,
                        code: "EMPTY_AUDIT_LOG".to_string(),
                        message: "Audit log file contains zero entries.".to_string(),
                    }],
                    elapsed_ms: started.elapsed().as_millis() as u64,
                };
            }

            let genesis_hash = extract_first_entry_hash(audit_path);
            let tip_hash = (summary.head_hash != GENESIS).then_some(summary.head_hash);

            AuditVerificationReport {
                run_id,
                audit_path: Some(path_display),
                verified: true,
                entry_count: summary.entries_checked,
                genesis_hash,
                tip_hash,
                violations: Vec::new(),
                elapsed_ms: started.elapsed().as_millis() as u64,
            }
        }
        Err(err) => AuditVerificationReport {
            run_id,
            audit_path: Some(path_display),
            verified: false,
            entry_count: 0,
            genesis_hash: None,
            tip_hash: None,
            violations: vec![map_chain_error(err)],
            elapsed_ms: started.elapsed().as_millis() as u64,
        },
    }
}

/// Verify the SHA-256 audit chain for `run_id` (or the latest run when `None`).
///
/// Prefers an on-disk JSONL audit file verified via `codeguardian_audit::verify_chain`,
/// falling back to the daemon's `audit.verify` RPC endpoint when the trail is stored in SQLite.
pub async fn verify_audit_chain(
    opts: &GlobalOpts,
    run_id: Option<&str>,
) -> AuditVerificationReport {
    let started = Instant::now();
    let repo_root = fs::canonicalize(&opts.repo).unwrap_or_else(|_| opts.repo.clone());

    if let Some((resolved_run_id, audit_path)) = resolve_audit_log_path(&repo_root, run_id) {
        return verify_audit_file(resolved_run_id, &audit_path, started).await;
    }

    if !opts.no_daemon {
        if let Some(report) = try_verify_via_daemon(opts, run_id, started).await {
            return report;
        }
    }

    let missing_id = run_id.unwrap_or("latest").to_string();
    AuditVerificationReport {
        run_id: missing_id.clone(),
        audit_path: None,
        verified: run_id.is_none(),
        entry_count: 0,
        genesis_hash: None,
        tip_hash: None,
        violations: if run_id.is_some() {
            vec![AuditViolation {
                line: 0,
                code: "AUDIT_NOT_FOUND".to_string(),
                message: format!(
                    "No audit log file or daemon record found for run `{missing_id}`."
                ),
            }]
        } else {
            Vec::new()
        },
        elapsed_ms: started.elapsed().as_millis() as u64,
    }
}

/// Execute `cg audit` and emit human, JSON, or quiet output.
pub async fn handle_audit(args: &AuditArgs, opts: &GlobalOpts) -> Result<i32> {
    let mode = opts.output_mode();
    let report = verify_audit_chain(opts, args.run_id.as_deref()).await;

    match mode {
        OutputMode::Json | OutputMode::Sarif => {
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
        OutputMode::Quiet => {
            println!(
                "verified={} run_id={} entries={} violations={}",
                report.verified,
                report.run_id,
                report.entry_count,
                report.violations.len()
            );
        }
        OutputMode::Human => {
            let seal = if report.verified {
                "SEALED (SHA-256 VERIFIED)"
            } else {
                "BROKEN (INTEGRITY VIOLATION)"
            };
            println!(
                "Audit Chain: {} | run={} | entries={} | {}ms",
                seal, report.run_id, report.entry_count, report.elapsed_ms
            );
            if let Some(ref path) = report.audit_path {
                println!("  Log Path:     {path}");
            }
            if let Some(ref genesis) = report.genesis_hash {
                println!("  Genesis Hash: {genesis}");
            }
            if let Some(ref tip) = report.tip_hash {
                println!("  Chain Tip:    {tip}");
            }
            if !report.violations.is_empty() {
                println!("\nIntegrity Violations:");
                for v in &report.violations {
                    println!("  • [line {}] {}: {}", v.line, v.code, v.message);
                }
            }
        }
    }

    Ok(if report.verified { 0 } else { 1 })
}

async fn try_verify_via_daemon(
    opts: &GlobalOpts,
    run_id: Option<&str>,
    started: Instant,
) -> Option<AuditVerificationReport> {
    let health = inspect_daemon_health(opts).await;
    if !health.reachable {
        return None;
    }

    let lock_path = opts.resolved_lockfile();
    let token = health.token.clone().or_else(|| {
        read_lockfile(&lock_path).and_then(|lock| lock.bearer_token().map(ToString::to_string))
    });

    let mut client = DaemonRpcClient::connect_with_token(&health.ws_url, token.as_deref())
        .await
        .ok()?;
    let response = client.verify_audit(run_id, None).await;
    client.close().await;

    let payload = response.ok()?;
    let valid = payload
        .get("valid")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let entries_checked = payload
        .get("entries_checked")
        .and_then(Value::as_u64)
        .unwrap_or(0) as usize;
    let head_hash = payload
        .get("head_hash")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|h| !h.is_empty() && *h != GENESIS)
        .map(ToString::to_string);

    let mut violations = Vec::new();
    if !valid {
        let broken_at = payload
            .get("broken_at")
            .and_then(Value::as_u64)
            .map(|idx| idx as usize + 1)
            .unwrap_or(0);
        violations.push(AuditViolation {
            line: broken_at,
            code: "BROKEN_HASH_LINK".to_string(),
            message: format!("Daemon SQLite audit chain verification failed at entry {broken_at}."),
        });
    }

    Some(AuditVerificationReport {
        run_id: run_id.unwrap_or("sqlite").to_string(),
        audit_path: Some(opts.resolved_db_path().display().to_string()),
        verified: valid,
        entry_count: entries_checked,
        genesis_hash: None,
        tip_hash: head_hash,
        violations,
        elapsed_ms: started.elapsed().as_millis() as u64,
    })
}

fn map_chain_error(err: ChainError) -> AuditViolation {
    match err {
        ChainError::Io(io_err) => AuditViolation {
            line: 0,
            code: "AUDIT_IO_ERROR".to_string(),
            message: format!("Failed to read audit log: {io_err}"),
        },
        ChainError::Parse { line, source } => AuditViolation {
            line,
            code: "INVALID_JSON".to_string(),
            message: format!("Malformed JSONL record: {source}"),
        },
        ChainError::PayloadHashMismatch {
            line,
            expected,
            actual,
        } => AuditViolation {
            line,
            code: "PAYLOAD_HASH_MISMATCH".to_string(),
            message: format!(
                "Payload hash mismatch on line {line}: recorded `{expected}`, computed `{actual}`."
            ),
        },
        ChainError::PrevHashMismatch {
            line,
            expected,
            actual,
        } => AuditViolation {
            line,
            code: "BROKEN_HASH_LINK".to_string(),
            message: format!(
                "Chain link mismatch on line {line}: expected prev_hash `{expected}`, found `{actual}`."
            ),
        },
        ChainError::EntryHashMismatch {
            line,
            expected,
            actual,
        } => AuditViolation {
            line,
            code: "ENTRY_HASH_MISMATCH".to_string(),
            message: format!(
                "Entry hash mismatch on line {line}: expected `{expected}`, found `{actual}`."
            ),
        },
    }
}

fn extract_first_entry_hash(audit_path: &Path) -> Option<String> {
    let raw = fs::read_to_string(audit_path).ok()?;
    let first_line = raw.lines().find(|line| !line.trim().is_empty())?;
    let entry: AuditEntry = serde_json::from_str(first_line).ok()?;
    Some(entry.entry_hash)
}

fn resolve_audit_log_path(repo_root: &Path, run_id: Option<&str>) -> Option<(String, PathBuf)> {
    let local_cg = repo_root.join(".codeguardian");
    let global_cg = GlobalOpts::codeguardian_home();

    if let Some(requested) = run_id.map(str::trim).filter(|s| !s.is_empty()) {
        for base in [&local_cg, &global_cg] {
            for rel in [
                format!("runs/{requested}/audit.jsonl"),
                format!("runs/{requested}/events.jsonl"),
                format!("audit/{requested}.jsonl"),
            ] {
                let candidate = base.join(&rel);
                if candidate.is_file() {
                    return Some((requested.to_string(), candidate));
                }
            }
        }
        return None;
    }

    let mut candidates: Vec<(SystemTime, String, PathBuf)> = Vec::new();
    for base in [&local_cg, &global_cg] {
        let runs_dir = base.join("runs");
        if let Ok(entries) = fs::read_dir(&runs_dir) {
            for entry in entries.flatten() {
                let path = entry.path();
                if !path.is_dir() {
                    continue;
                }
                let Some(id_str) = path.file_name().and_then(|n| n.to_str()) else {
                    continue;
                };
                for file_name in ["audit.jsonl", "events.jsonl"] {
                    let log_file = path.join(file_name);
                    if log_file.is_file() {
                        let mtime = fs::metadata(&log_file)
                            .and_then(|m| m.modified())
                            .unwrap_or(SystemTime::UNIX_EPOCH);
                        candidates.push((mtime, id_str.to_string(), log_file));
                    }
                }
            }
        }

        let audit_dir = base.join("audit");
        if let Ok(entries) = fs::read_dir(&audit_dir) {
            for entry in entries.flatten() {
                let path = entry.path();
                if path.extension().and_then(|e| e.to_str()) == Some("jsonl") {
                    let id_str = path
                        .file_stem()
                        .and_then(|n| n.to_str())
                        .unwrap_or("latest")
                        .to_string();
                    let mtime = fs::metadata(&path)
                        .and_then(|m| m.modified())
                        .unwrap_or(SystemTime::UNIX_EPOCH);
                    candidates.push((mtime, id_str, path));
                }
            }
        }
    }

    candidates.sort_by_key(|a| std::cmp::Reverse(a.0));
    candidates
        .into_iter()
        .next()
        .map(|(_, id, path)| (id, path))
}

#[cfg(test)]
mod tests {
    use super::*;
    use codeguardian_audit::AuditWriter;
    use serde_json::json;

    #[tokio::test]
    async fn verifies_valid_audit_chain_via_codeguardian_audit() {
        let dir = std::env::temp_dir().join(format!("cg-audit-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        let log_path = dir.join("audit.jsonl");

        let writer = AuditWriter::new(&log_path);
        let first = writer
            .append(json!({ "event": "run.started", "run_id": "run-test" }))
            .await
            .expect("append genesis entry");
        let second = writer
            .append(json!({ "event": "run.completed", "run_id": "run-test" }))
            .await
            .expect("append second entry");

        let report = verify_audit_file("run-test".to_string(), &log_path, Instant::now()).await;
        assert!(report.verified);
        assert_eq!(report.entry_count, 2);
        assert_eq!(
            report.genesis_hash.as_deref(),
            Some(first.entry_hash.as_str())
        );
        assert_eq!(report.tip_hash.as_deref(), Some(second.entry_hash.as_str()));
        assert!(report.violations.is_empty());

        let _ = fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn detects_tampered_entry_via_codeguardian_audit() {
        let dir = std::env::temp_dir().join(format!("cg-audit-tamper-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        let log_path = dir.join("audit.jsonl");

        let writer = AuditWriter::new(&log_path);
        writer
            .append(json!({ "event": "run.started", "approved": false }))
            .await
            .expect("append entry");

        let tampered = fs::read_to_string(&log_path)
            .expect("read log")
            .replace("\"approved\":false", "\"approved\":true");
        fs::write(&log_path, tampered).expect("write tampered log");

        let report = verify_audit_file("run-tamper".to_string(), &log_path, Instant::now()).await;
        assert!(!report.verified);
        assert_eq!(report.violations.len(), 1);
        assert_eq!(report.violations[0].code, "PAYLOAD_HASH_MISMATCH");

        let _ = fs::remove_dir_all(&dir);
    }
}
