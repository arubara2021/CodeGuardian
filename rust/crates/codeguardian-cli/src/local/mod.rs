//! Native Rust deterministic analysis modules and local subcommand dispatcher.

pub mod audit;
pub mod blast;
pub mod recon;
pub mod status;
pub mod verify;

use std::collections::BTreeSet;
use std::fs;
use std::time::Instant;

use anyhow::Result;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::cli::{CheckArgs, Commands, GlobalOpts, OutputMode, VerifyArgs};
use crate::local::audit::handle_audit;
use crate::local::blast::{
    compute_blast_for_seeds, compute_blast_radius, handle_blast, BlastReport, RiskBand,
};
use crate::local::recon::{git_changed_files, handle_recon, run_recon, ReconReport};
use crate::local::status::handle_status;
use crate::local::verify::{handle_verify, run_verify, VerifyReport};

/// Combined offline 4-stage audit report (`recon` -> `blast` -> `verify` -> local policy review).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LocalCheckReport {
    pub repo_root: String,
    pub target: Option<String>,
    pub changed_only: bool,
    pub fast: bool,
    pub passed: bool,
    pub recon: ReconReport,
    pub blast: BlastReport,
    pub verify: VerifyReport,
    pub review_notes: Vec<String>,
    pub elapsed_ms: u64,
}

/// Dispatch deterministic local subcommands (`recon`, `blast`, `verify`, `audit`, `status`,
/// and offline `check`). Returns `None` when the command requires the agentic runtime daemon.
pub async fn try_dispatch_local(cmd: &Commands, opts: &GlobalOpts) -> Option<Result<i32>> {
    let mode = opts.output_mode();

    match cmd {
        Commands::Recon(args) => Some(handle_recon(args, &opts.repo, mode)),
        Commands::Blast(args) => Some(handle_blast(args, &opts.repo, mode)),
        Commands::Verify(args) => Some(handle_verify(args, &opts.repo, mode).await),
        Commands::Audit(args) => Some(handle_audit(args, opts).await),
        Commands::Status(args) => Some(handle_status(args, opts).await),
        Commands::Check(args) if opts.no_daemon => Some(handle_local_check(args, opts).await),
        _ => None,
    }
}

/// Run an in-process 4-stage deterministic check (`recon` -> `blast` -> `verify` -> review)
/// when `--no-daemon` is active or the background daemon is unavailable.
pub async fn handle_local_check(args: &CheckArgs, opts: &GlobalOpts) -> Result<i32> {
    let started = Instant::now();
    let repo_root = fs::canonicalize(&opts.repo).unwrap_or_else(|_| opts.repo.clone());
    let mode = opts.output_mode();

    let scan_root = repo_root.clone();
    let target_clone = args.target.clone();
    let changed_only = args.changed;

    let (recon, blast) = tokio::task::spawn_blocking(move || {
        let index = run_recon(&scan_root);
        let blast_report = if changed_only {
            let changed_set: BTreeSet<String> = git_changed_files(&scan_root).into_iter().collect();
            let seeds: Vec<String> = index
                .files
                .iter()
                .filter(|f| changed_set.contains(&f.path))
                .map(|f| f.path.clone())
                .collect();
            compute_blast_for_seeds(&index, Some("--changed".to_string()), seeds, 4, None)
        } else {
            compute_blast_radius(&scan_root, target_clone.as_deref(), Some(&index), 4, None)
        };
        (index, blast_report)
    })
    .await?;

    let verify_args = VerifyArgs {
        target: args.target.clone(),
        changed: args.changed,
        skip_tests: args.skip_tests || args.fast,
        timeout: 120,
        target_flag: None,
    };
    let verify = run_verify(&verify_args, &repo_root).await;

    let mut review_notes = Vec::new();
    match blast.effective_band {
        RiskBand::Block => {
            review_notes.push(format!(
                "Blast radius band is BLOCK (score {:.1}/100); human review required before mutation.",
                blast.risk_score
            ));
        }
        RiskBand::Review => {
            review_notes.push(format!(
                "Blast radius band is REVIEW (score {:.1}/100); {} downstream caller(s) impacted.",
                blast.risk_score,
                blast.impacted.len()
            ));
        }
        RiskBand::Proceed => {
            review_notes.push(format!(
                "Blast radius band is PROCEED (score {:.1}/100).",
                blast.risk_score
            ));
        }
    }

    if !blast.contract_violations.is_empty() {
        review_notes.push(format!(
            "Detected {} static contract violation(s) across call sites.",
            blast.contract_violations.len()
        ));
    }
    if blast.unresolved_call_sites > 0 {
        review_notes.push(format!(
            "{} dynamic/unresolved call site(s) could not be statically bound.",
            blast.unresolved_call_sites
        ));
    }
    if !verify.passed {
        review_notes.push(format!(
            "Verification gates reported {} diagnostic(s).",
            verify.diagnostics.len()
        ));
    }
    if let Some(ref directive) = args.directive {
        review_notes.push(format!(
            "Local offline check focused on directive: `{directive}`."
        ));
    }
    if args.fix {
        review_notes.push(
            "Automated patch remediation (`--fix`) requires the agentic daemon; run without `--no-daemon`."
                .to_string(),
        );
    }

    let passed = verify.passed && blast.effective_band != RiskBand::Block;
    let report = LocalCheckReport {
        repo_root: repo_root.display().to_string(),
        target: args.target.clone(),
        changed_only: args.changed,
        fast: args.fast,
        passed,
        recon,
        blast,
        verify,
        review_notes,
        elapsed_ms: started.elapsed().as_millis() as u64,
    };

    match mode {
        OutputMode::Json => {
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
        OutputMode::Sarif => {
            let sarif = render_local_check_sarif(&report);
            println!("{}", serde_json::to_string_pretty(&sarif)?);
        }
        OutputMode::Quiet => {
            println!(
                "passed={} band={} score={:.1} diagnostics={} elapsed_ms={}",
                report.passed,
                report.blast.effective_band.as_str(),
                report.blast.risk_score,
                report.verify.diagnostics.len(),
                report.elapsed_ms
            );
        }
        OutputMode::Human => {
            println!(
                "CodeGuardian 4-Stage Local Check: {} ({}ms)",
                if report.passed { "PASSED" } else { "FAILED" },
                report.elapsed_ms
            );
            println!(
                "  [1/4] Recon:  {} files · {} symbols · {} CPG edges",
                report.recon.files.len(),
                report.recon.symbols.len(),
                report.recon.graph_stats.edge_count
            );
            println!(
                "  [2/4] Blast:  {} (score {:.1}/100 · {} impacted · {} contract violation(s))",
                report.blast.effective_band.as_str().to_uppercase(),
                report.blast.risk_score,
                report.blast.impacted.len(),
                report.blast.contract_violations.len()
            );
            println!(
                "  [3/4] Verify: {} ({} gate(s) · {} diagnostic(s))",
                if report.verify.passed {
                    "PASSED"
                } else {
                    "FAILED"
                },
                report.verify.gates.len(),
                report.verify.diagnostics.len()
            );
            println!("  [4/4] Review:");
            for note in &report.review_notes {
                println!("        • {note}");
            }
        }
    }

    Ok(if report.passed { 0 } else { 1 })
}

fn render_local_check_sarif(report: &LocalCheckReport) -> Value {
    let mut results: Vec<Value> = report
        .verify
        .diagnostics
        .iter()
        .map(|d| {
            let mut location = json!({});
            if let Some(ref file) = d.file {
                let mut region = json!({});
                if let Some(line) = d.line {
                    region["startLine"] = json!(line);
                }
                if let Some(col) = d.column {
                    region["startColumn"] = json!(col);
                }
                location = json!({
                    "physicalLocation": {
                        "artifactLocation": { "uri": file },
                        "region": region,
                    }
                });
            }

            json!({
                "ruleId": d.code.clone().unwrap_or_else(|| d.gate.clone()),
                "level": if d.severity == "warning" { "warning" } else { "error" },
                "message": { "text": d.message },
                "locations": if d.file.is_some() { json!([location]) } else { json!([]) },
            })
        })
        .collect();

    for v in &report.blast.contract_violations {
        results.push(json!({
            "ruleId": "blast-contract-violation",
            "level": "error",
            "message": {
                "text": format!("{}: {} ({})", v.caller_qualified_name, v.risk, v.assumption)
            },
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": { "uri": v.caller_file_path },
                    "region": { "startLine": v.caller_line },
                }
            }],
        }));
    }

    json!({
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {
                "driver": {
                    "name": "codeguardian-local-check",
                    "version": env!("CARGO_PKG_VERSION"),
                }
            },
            "results": results,
        }]
    })
}
