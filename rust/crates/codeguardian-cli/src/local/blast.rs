//! Call-graph blast radius and risk band analysis backed by `codeguardian-blast`.
//!
//! Resolves target declarations in the Code Property Graph (`resolve_target`), walks direct
//! and transitive callers (`compute_direct_callers`, `compute_transitive_callers`), detects
//! bare-return contract violations (`detect_contract_violations`) and uncovered callers
//! (`detect_coverage_gaps`), and computes deterministic risk scores and bands
//! (`compute_blast_score`, `recommend`).

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;
use std::time::Instant;

use anyhow::Result;
use codeguardian_blast::callers::count_unresolved_call_sites;
use codeguardian_blast::{
    compute_blast_score, compute_direct_callers, compute_transitive_callers,
    detect_contract_violations, detect_coverage_gaps, recommend, resolve_target, BlastTarget,
    CallKind, Caller, ContractViolation, CoverageGap, Recommendation, Risk, MAX_TRANSITIVE_CALLERS,
};
use codeguardian_kernel::CodePropertyGraph;
use serde::{Deserialize, Serialize};

use crate::cli::{BlastArgs, OutputMode, RiskBandArg};
use crate::local::recon::{
    collect_repository_sources, git_changed_files, run_recon_with_cpg, ReconReport,
};

/// Risk decision band mapped from `codeguardian_blast::Recommendation`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RiskBand {
    Proceed,
    Review,
    Block,
}

impl RiskBand {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Proceed => "proceed",
            Self::Review => "review",
            Self::Block => "block",
        }
    }
}

impl From<Recommendation> for RiskBand {
    fn from(rec: Recommendation) -> Self {
        match rec {
            Recommendation::Proceed => Self::Proceed,
            Recommendation::Review => Self::Review,
            Recommendation::Block => Self::Block,
        }
    }
}

impl From<RiskBandArg> for RiskBand {
    fn from(arg: RiskBandArg) -> Self {
        match arg {
            RiskBandArg::Proceed => Self::Proceed,
            RiskBandArg::Review => Self::Review,
            RiskBandArg::Block => Self::Block,
        }
    }
}

/// Resolved declaration target analyzed in the CPG.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResolvedBlastTarget {
    pub node_id: u32,
    pub file_path: String,
    pub qualified_name: String,
}

/// Downstream caller impacted directly or transitively by changes to the target(s).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ImpactedCaller {
    pub node_id: u32,
    pub qualified_name: String,
    pub file_path: String,
    pub line: u32,
    pub depth: u32,
    pub call_kind: String,
}

/// Serializable contract violation record produced by `detect_contract_violations`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BlastViolationRecord {
    pub caller_node_id: u32,
    pub caller_qualified_name: String,
    pub caller_file_path: String,
    pub caller_line: u32,
    pub target_node_id: u32,
    pub assumption: String,
    pub risk: String,
}

/// Serializable coverage gap record produced by `detect_coverage_gaps`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BlastCoverageGapRecord {
    pub caller_node_id: u32,
    pub caller_qualified_name: String,
    pub caller_file_path: String,
    pub caller_line: u32,
    pub reason: String,
}

/// Complete blast radius report for one or more resolved CPG targets.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BlastReport {
    pub repo_root: String,
    pub target: Option<String>,
    pub resolved_targets: Vec<ResolvedBlastTarget>,
    pub computed_band: RiskBand,
    pub effective_band: RiskBand,
    pub risk_score: f64,
    pub direct_callers: usize,
    pub transitive_callers: usize,
    pub unresolved_call_sites: usize,
    pub contract_violations: Vec<BlastViolationRecord>,
    pub coverage_gaps: Vec<BlastCoverageGapRecord>,
    pub impacted: Vec<ImpactedCaller>,
    pub truncated: bool,
    pub elapsed_ms: u64,
}

/// Compute blast radius for a set of repository-relative seed file paths using `codeguardian-blast`.
pub fn compute_blast_for_seeds(
    index: &ReconReport,
    target_label: Option<String>,
    seed_files: Vec<String>,
    max_depth: usize,
    band_override: Option<RiskBandArg>,
) -> BlastReport {
    let started = Instant::now();
    let repo_root = Path::new(&index.repo_root);
    let sources = collect_repository_sources(repo_root);
    let Ok(cpg) = CodePropertyGraph::build(&sources) else {
        return empty_blast_report(
            index.repo_root.clone(),
            target_label,
            band_override,
            started,
        );
    };

    let seed_set: BTreeSet<String> = seed_files
        .into_iter()
        .map(|s| s.trim().replace('\\', "/"))
        .filter(|s| !s.is_empty())
        .collect();

    let candidates: Vec<BlastTarget> = index
        .symbols
        .iter()
        .filter(|sym| seed_set.contains(&sym.file_path))
        .map(|sym| BlastTarget {
            file_path: sym.file_path.clone(),
            qualified_name: sym.qualified_name.clone(),
        })
        .collect();

    evaluate_blast_targets(
        &cpg,
        index.repo_root.clone(),
        target_label,
        &candidates,
        max_depth,
        band_override,
        started,
    )
}

/// Compute blast radius for an optional target (`file.py`, `file.py:Symbol`, or `Symbol`).
pub fn compute_blast_radius(
    repo: &Path,
    target: Option<&str>,
    precomputed_recon: Option<&ReconReport>,
    max_depth: usize,
    band_override: Option<RiskBandArg>,
) -> BlastReport {
    let started = Instant::now();
    let repo_root = fs::canonicalize(repo).unwrap_or_else(|_| repo.to_path_buf());
    let repo_root_str = repo_root.display().to_string();

    let (owned_recon, prebuilt_cpg) = match precomputed_recon {
        Some(existing) => (existing.clone(), None),
        None => {
            let (recon, _sources, cpg) = run_recon_with_cpg(&repo_root);
            (recon, cpg)
        }
    };

    let cpg = match prebuilt_cpg {
        Some(graph) => graph,
        None => {
            let sources = collect_repository_sources(&repo_root);
            match CodePropertyGraph::build(&sources) {
                Ok(graph) => graph,
                Err(_) => {
                    return empty_blast_report(
                        repo_root_str,
                        target.map(ToString::to_string),
                        band_override,
                        started,
                    );
                }
            }
        }
    };

    let candidates = collect_target_candidates(&owned_recon, target);
    evaluate_blast_targets(
        &cpg,
        repo_root_str,
        target.map(ToString::to_string),
        &candidates,
        max_depth,
        band_override,
        started,
    )
}

/// Execute `cg blast` and emit Human, JSON, or Quiet output.
pub fn handle_blast(args: &BlastArgs, repo: &Path, mode: OutputMode) -> Result<i32> {
    let started = Instant::now();
    let repo_root = fs::canonicalize(repo).unwrap_or_else(|_| repo.to_path_buf());
    let (recon, _sources, cpg_opt) = run_recon_with_cpg(&repo_root);

    let report = if args.changed {
        let changed = git_changed_files(&repo_root);
        let changed_set: BTreeSet<String> = changed.into_iter().collect();
        let candidates: Vec<BlastTarget> = recon
            .symbols
            .iter()
            .filter(|sym| changed_set.contains(&sym.file_path))
            .map(|sym| BlastTarget {
                file_path: sym.file_path.clone(),
                qualified_name: sym.qualified_name.clone(),
            })
            .collect();

        match cpg_opt {
            Some(ref cpg) => evaluate_blast_targets(
                cpg,
                recon.repo_root.clone(),
                Some("--changed".to_string()),
                &candidates,
                args.max_depth,
                args.band_override,
                started,
            ),
            None => empty_blast_report(
                recon.repo_root.clone(),
                Some("--changed".to_string()),
                args.band_override,
                started,
            ),
        }
    } else if let Some(ref cpg) = cpg_opt {
        let candidates = collect_target_candidates(&recon, args.target.as_deref());
        evaluate_blast_targets(
            cpg,
            recon.repo_root.clone(),
            args.target.clone(),
            &candidates,
            args.max_depth,
            args.band_override,
            started,
        )
    } else {
        compute_blast_radius(
            &repo_root,
            args.target.as_deref(),
            Some(&recon),
            args.max_depth,
            args.band_override,
        )
    };

    match mode {
        OutputMode::Json | OutputMode::Sarif => {
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
        OutputMode::Quiet => {
            println!(
                "band={} computed={} score={:.1} direct={} transitive={} unresolved={} violations={} gaps={} elapsed_ms={}",
                report.effective_band.as_str(),
                report.computed_band.as_str(),
                report.risk_score,
                report.direct_callers,
                report.transitive_callers,
                report.unresolved_call_sites,
                report.contract_violations.len(),
                report.coverage_gaps.len(),
                report.elapsed_ms
            );
        }
        OutputMode::Human => {
            println!(
                "CodeGuardian Blast Radius: {} (score {:.1}/100 · {}ms)",
                report.effective_band.as_str().to_uppercase(),
                report.risk_score,
                report.elapsed_ms
            );
            if report.effective_band != report.computed_band {
                println!(
                    "  Band Override:  {} (computed {})",
                    report.effective_band.as_str().to_uppercase(),
                    report.computed_band.as_str().to_uppercase()
                );
            }
            println!(
                "  Targets:        {} resolved declaration(s)",
                report.resolved_targets.len()
            );
            println!(
                "  Callers:        {} direct · {} transitive · {} unresolved call site(s){}",
                report.direct_callers,
                report.transitive_callers,
                report.unresolved_call_sites,
                if report.truncated { " [truncated]" } else { "" }
            );
            println!(
                "  Risk Signals:   {} contract violation(s) · {} coverage gap(s)",
                report.contract_violations.len(),
                report.coverage_gaps.len()
            );

            if !report.contract_violations.is_empty() {
                println!("\nContract Violations:");
                for v in &report.contract_violations {
                    println!(
                        "  • [{}] {} ({}:{}) — {}",
                        v.risk.to_uppercase(),
                        v.caller_qualified_name,
                        v.caller_file_path,
                        v.caller_line,
                        v.assumption
                    );
                }
            }

            if !report.impacted.is_empty() {
                println!("\nImpacted Callers:");
                for caller in report.impacted.iter().take(25) {
                    println!(
                        "  • [d={} · {}] {} ({}:{})",
                        caller.depth,
                        caller.call_kind,
                        caller.qualified_name,
                        caller.file_path,
                        caller.line
                    );
                }
            }

            if !report.coverage_gaps.is_empty() {
                println!("\nCoverage Gaps:");
                for gap in report.coverage_gaps.iter().take(25) {
                    println!(
                        "  • {} ({}:{}) — {}",
                        gap.caller_qualified_name,
                        gap.caller_file_path,
                        gap.caller_line,
                        gap.reason
                    );
                }
            }
        }
    }

    Ok(if report.effective_band == RiskBand::Block {
        1
    } else {
        0
    })
}

fn collect_target_candidates(recon: &ReconReport, raw_target: Option<&str>) -> Vec<BlastTarget> {
    let Some(trimmed) = raw_target.map(str::trim).filter(|s| !s.is_empty()) else {
        let Some(top_hotspot) = recon.hotspots.first() else {
            return Vec::new();
        };
        return recon
            .symbols
            .iter()
            .filter(|sym| sym.file_path == top_hotspot.path)
            .map(|sym| BlastTarget {
                file_path: sym.file_path.clone(),
                qualified_name: sym.qualified_name.clone(),
            })
            .collect();
    };

    let normalized = trimmed.replace('\\', "/");

    // 1. Explicit `<file_path>:<qualified_name>` syntax (e.g., `src/auth.py:Auth.login`)
    if let Some((file_part, sym_part)) = normalized.rsplit_once(':') {
        if !file_part.is_empty() && !sym_part.is_empty() {
            return vec![BlastTarget {
                file_path: file_part.to_string(),
                qualified_name: sym_part.to_string(),
            }];
        }
    }

    // 2. Exact file path or directory prefix match
    let file_matches: Vec<BlastTarget> = recon
        .symbols
        .iter()
        .filter(|sym| {
            sym.file_path == normalized
                || sym
                    .file_path
                    .starts_with(&format!("{}/", normalized.trim_end_matches('/')))
        })
        .map(|sym| BlastTarget {
            file_path: sym.file_path.clone(),
            qualified_name: sym.qualified_name.clone(),
        })
        .collect();
    if !file_matches.is_empty() {
        return file_matches;
    }

    // 3. Qualified or simple symbol name match across repository
    recon
        .symbols
        .iter()
        .filter(|sym| sym.qualified_name == normalized || sym.simple_name == normalized)
        .map(|sym| BlastTarget {
            file_path: sym.file_path.clone(),
            qualified_name: sym.qualified_name.clone(),
        })
        .collect()
}

fn evaluate_blast_targets(
    cpg: &CodePropertyGraph,
    repo_root: String,
    target_label: Option<String>,
    candidates: &[BlastTarget],
    max_depth: usize,
    band_override: Option<RiskBandArg>,
    started: Instant,
) -> BlastReport {
    let mut resolved_targets = Vec::new();
    let mut seen_target_nodes = BTreeSet::new();

    for candidate in candidates {
        if let Ok(node_id) = resolve_target(cpg, candidate) {
            if seen_target_nodes.insert(node_id) {
                resolved_targets.push(ResolvedBlastTarget {
                    node_id,
                    file_path: candidate.file_path.clone(),
                    qualified_name: candidate.qualified_name.clone(),
                });
            }
        }
    }

    if resolved_targets.is_empty() {
        return empty_blast_report(repo_root, target_label, band_override, started);
    }

    let depth_limit = if max_depth == 0 {
        u32::MAX
    } else {
        max_depth as u32
    };

    let mut merged_callers: BTreeMap<u32, Caller> = BTreeMap::new();
    let mut violation_records: Vec<BlastViolationRecord> = Vec::new();
    let mut seen_violation_pairs: BTreeSet<(u32, u32)> = BTreeSet::new();
    let mut unresolved_call_sites = 0usize;
    let mut truncated = false;

    for target in &resolved_targets {
        unresolved_call_sites += count_unresolved_call_sites(cpg, target.node_id);

        let direct = compute_direct_callers(cpg, target.node_id);
        let (transitive, was_truncated) =
            compute_transitive_callers(cpg, target.node_id, MAX_TRANSITIVE_CALLERS);
        if was_truncated {
            truncated = true;
        }

        let mut target_callers: Vec<Caller> = Vec::new();
        for caller in direct.into_iter().chain(transitive) {
            if seen_target_nodes.contains(&caller.node_id) || caller.depth > depth_limit {
                continue;
            }
            target_callers.push(caller.clone());

            merged_callers
                .entry(caller.node_id)
                .and_modify(|existing| {
                    if caller.depth < existing.depth {
                        existing.depth = caller.depth;
                    }
                    if caller.call_kind == CallKind::Direct {
                        existing.call_kind = CallKind::Direct;
                    }
                })
                .or_insert(caller);
        }

        for violation in detect_contract_violations(cpg, target.node_id, &target_callers) {
            if seen_violation_pairs.insert((violation.caller_node_id, violation.target_node_id)) {
                violation_records.push(map_contract_violation(violation));
            }
        }
    }

    let mut all_callers: Vec<Caller> = merged_callers.into_values().collect();
    all_callers.sort_by_key(|c| (c.depth, c.node_id));

    let coverage_gaps: Vec<BlastCoverageGapRecord> = detect_coverage_gaps(cpg, &all_callers)
        .into_iter()
        .map(map_coverage_gap)
        .collect();

    let direct_count = all_callers
        .iter()
        .filter(|c| c.call_kind == CallKind::Direct)
        .count() as u32;
    let transitive_only_count = all_callers
        .iter()
        .filter(|c| c.call_kind == CallKind::Transitive)
        .count() as u32;
    let violation_count = violation_records.len() as u32;
    let gap_count = coverage_gaps.len() as u32;

    let raw_score = compute_blast_score(
        direct_count,
        transitive_only_count,
        violation_count,
        gap_count,
    );
    let critical_count = violation_records
        .iter()
        .filter(|v| v.risk == "critical")
        .count() as u32;
    let computed_band = RiskBand::from(recommend(raw_score, critical_count));
    let effective_band = band_override.map(RiskBand::from).unwrap_or(computed_band);

    let impacted: Vec<ImpactedCaller> = all_callers
        .into_iter()
        .map(|caller| ImpactedCaller {
            node_id: caller.node_id,
            qualified_name: caller.qualified_name,
            file_path: caller.file_path,
            line: caller.line,
            depth: caller.depth,
            call_kind: match caller.call_kind {
                CallKind::Direct => "direct".to_string(),
                CallKind::Transitive => "transitive".to_string(),
            },
        })
        .collect();

    BlastReport {
        repo_root,
        target: target_label,
        resolved_targets,
        computed_band,
        effective_band,
        risk_score: f64::from(raw_score),
        direct_callers: direct_count as usize,
        transitive_callers: transitive_only_count as usize,
        unresolved_call_sites,
        contract_violations: violation_records,
        coverage_gaps,
        impacted,
        truncated,
        elapsed_ms: started.elapsed().as_millis() as u64,
    }
}

fn empty_blast_report(
    repo_root: String,
    target: Option<String>,
    band_override: Option<RiskBandArg>,
    started: Instant,
) -> BlastReport {
    let computed_band = RiskBand::from(recommend(0, 0));
    let effective_band = band_override.map(RiskBand::from).unwrap_or(computed_band);
    BlastReport {
        repo_root,
        target,
        resolved_targets: Vec::new(),
        computed_band,
        effective_band,
        risk_score: 0.0,
        direct_callers: 0,
        transitive_callers: 0,
        unresolved_call_sites: 0,
        contract_violations: Vec::new(),
        coverage_gaps: Vec::new(),
        impacted: Vec::new(),
        truncated: false,
        elapsed_ms: started.elapsed().as_millis() as u64,
    }
}

fn map_contract_violation(v: ContractViolation) -> BlastViolationRecord {
    BlastViolationRecord {
        caller_node_id: v.caller_node_id,
        caller_qualified_name: v.caller_qualified_name,
        caller_file_path: v.caller_file_path,
        caller_line: v.caller_line,
        target_node_id: v.target_node_id,
        assumption: v.assumption,
        risk: match v.risk {
            Risk::Info => "info".to_string(),
            Risk::Warning => "warning".to_string(),
            Risk::Critical => "critical".to_string(),
        },
    }
}

fn map_coverage_gap(g: CoverageGap) -> BlastCoverageGapRecord {
    BlastCoverageGapRecord {
        caller_node_id: g.caller_node_id,
        caller_qualified_name: g.caller_qualified_name,
        caller_file_path: g.caller_file_path,
        caller_line: g.caller_line,
        reason: g.reason,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blast_resolves_callers_violations_and_coverage_gaps_via_crate() {
        let dir = std::env::temp_dir().join(format!("cg-blast-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");

        fs::write(
            dir.join("repo_store.py"),
            "def find_user(uid):\n    if not uid:\n        return\n    return {'id': uid}\n",
        )
        .expect("write target file");

        fs::write(
            dir.join("api.py"),
            "from repo_store import find_user\n\ndef get_email(uid):\n    user = find_user(uid)\n    return user['email']\n",
        )
        .expect("write direct caller");

        fs::write(
            dir.join("handler.py"),
            "from api import get_email\n\ndef handle_request(uid):\n    return get_email(uid)\n",
        )
        .expect("write transitive caller");

        let report = compute_blast_radius(&dir, Some("repo_store.py:find_user"), None, 4, None);
        assert_eq!(report.resolved_targets.len(), 1);
        assert_eq!(report.direct_callers, 1);
        assert_eq!(report.transitive_callers, 1);
        assert_eq!(report.contract_violations.len(), 1);
        assert_eq!(
            report.contract_violations[0].caller_qualified_name,
            "get_email"
        );
        assert_eq!(report.coverage_gaps.len(), 2);
        assert!(report.risk_score > 0.0);

        let _ = fs::remove_dir_all(&dir);
    }
}
