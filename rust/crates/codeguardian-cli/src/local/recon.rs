//! Repository structural reconnaissance backed by `codeguardian-kernel`.
//!
//! Discovers supported source files, parses ASTs in batch via Tree-sitter (`parse_files`),
//! extracts scoped declarations (`extract_symbols`), builds a merged `CodePropertyGraph`,
//! and ranks architectural hotspots using real call-graph and control-flow metrics.

use std::collections::{BTreeSet, HashMap};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Instant;

use anyhow::Result;
use codeguardian_kernel::{
    dispatch_by_name, extract_symbols, parse_file, parse_files, AstArena, CodePropertyGraph,
    EdgeKind, GrammarSource, NodeKind, ParseResult, SourceFile, SymbolKind, NO_NODE,
};
use ignore::WalkBuilder;
use serde::{Deserialize, Serialize};

use crate::cli::{OutputMode, ReconArgs};

const MAX_SOURCE_FILE_BYTES: u64 = 2 * 1024 * 1024;

/// Indexed source file metadata derived from Tree-sitter AST parsing.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IndexedFile {
    pub path: String,
    pub language: String,
    pub line_count: usize,
    pub symbol_count: usize,
    pub imports: Vec<String>,
    pub had_parse_errors: bool,
}

/// Extracted declaration symbol with resolved source coordinates.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IndexedSymbol {
    pub qualified_name: String,
    pub simple_name: String,
    pub kind: String,
    pub file_path: String,
    pub line: u32,
    pub start_byte: u32,
    pub end_byte: u32,
}

/// Structural hotspot ranked from Code Property Graph call and control-flow density.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StructuralHotspot {
    pub path: String,
    pub language: String,
    pub symbol_count: usize,
    pub inbound_calls: usize,
    pub outbound_calls: usize,
    pub cfg_branches: usize,
    pub score: u32,
}

/// Summary metrics for the merged Code Property Graph.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct CpgGraphStats {
    pub file_count: usize,
    pub node_count: usize,
    pub edge_count: usize,
    pub call_edge_count: usize,
    pub unresolved_call_count: usize,
}

/// Complete repository reconnaissance index.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReconReport {
    pub repo_root: String,
    pub files: Vec<IndexedFile>,
    pub symbols: Vec<IndexedSymbol>,
    pub hotspots: Vec<StructuralHotspot>,
    pub graph_stats: CpgGraphStats,
    pub elapsed_ms: u64,
}

/// Build a full repository `ReconReport` using `codeguardian-kernel`.
pub fn run_recon(repo: &Path) -> ReconReport {
    let (report, _, _) = run_recon_with_cpg(repo);
    report
}

/// Build both the `ReconReport` and the underlying `CodePropertyGraph` so downstream
/// static passes (such as `blast`) can reuse the parsed graph without re-scanning disk.
pub fn run_recon_with_cpg(
    repo: &Path,
) -> (ReconReport, Vec<SourceFile>, Option<CodePropertyGraph>) {
    let started = Instant::now();
    let repo_root = fs::canonicalize(repo).unwrap_or_else(|_| repo.to_path_buf());
    let sources = collect_repository_sources(&repo_root);

    let parsed_entries = parse_source_batch(&sources);
    let cpg = CodePropertyGraph::build(&sources).ok();

    let mut files = Vec::with_capacity(sources.len());
    let mut symbols = Vec::new();
    let mut per_file_symbol_counts = vec![0usize; sources.len()];

    for (file_idx, source) in sources.iter().enumerate() {
        let line_count = source.content.lines().count();
        let mut file_symbol_count = 0usize;
        let mut imports = Vec::new();
        let mut had_parse_errors = false;

        if let Some(parsed) = &parsed_entries[file_idx] {
            had_parse_errors = parsed.had_errors;
            imports = extract_ast_imports(&parsed.arena, parsed.root, &source.content);

            let extracted = extract_symbols(&parsed.arena, parsed.root, file_idx as u32);
            for sym in extracted {
                if sym.kind == SymbolKind::Parameter {
                    continue;
                }
                file_symbol_count += 1;
                let line = parsed
                    .arena
                    .get(sym.node_id)
                    .map(|node| node.start_row + 1)
                    .unwrap_or(1);

                symbols.push(IndexedSymbol {
                    qualified_name: sym.qualified_name,
                    simple_name: sym.simple_name,
                    kind: symbol_kind_label(sym.kind).to_string(),
                    file_path: source.path.clone(),
                    line,
                    start_byte: sym.start_byte,
                    end_byte: sym.end_byte,
                });
            }
        }

        per_file_symbol_counts[file_idx] = file_symbol_count;
        files.push(IndexedFile {
            path: source.path.clone(),
            language: source.language.clone(),
            line_count,
            symbol_count: file_symbol_count,
            imports,
            had_parse_errors,
        });
    }

    let (hotspots, graph_stats) =
        compute_cpg_hotspots(&sources, &per_file_symbol_counts, cpg.as_ref());

    let report = ReconReport {
        repo_root: repo_root.display().to_string(),
        files,
        symbols,
        hotspots,
        graph_stats,
        elapsed_ms: started.elapsed().as_millis() as u64,
    };

    (report, sources, cpg)
}

/// Execute `cg recon` and emit Human, JSON, or Quiet output.
pub fn handle_recon(args: &ReconArgs, repo: &Path, mode: OutputMode) -> Result<i32> {
    let mut report = run_recon(repo);

    if let Some(raw_filter) = args
        .target
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        apply_target_filter(&mut report, raw_filter);
    }

    let limit = args.limit.max(1);

    match mode {
        OutputMode::Json | OutputMode::Sarif => {
            let mut bounded = report.clone();
            bounded.hotspots.truncate(limit);
            bounded.symbols.truncate(limit);
            println!("{}", serde_json::to_string_pretty(&bounded)?);
        }
        OutputMode::Quiet => {
            println!(
                "files={} symbols={} hotspots={} cpg_nodes={} cpg_edges={} elapsed_ms={}",
                report.files.len(),
                report.symbols.len(),
                report.hotspots.len(),
                report.graph_stats.node_count,
                report.graph_stats.edge_count,
                report.elapsed_ms
            );
        }
        OutputMode::Human => {
            println!(
                "CodeGuardian Recon: {} files · {} symbols · {} CPG nodes · {} CPG edges ({}ms)",
                report.files.len(),
                report.symbols.len(),
                report.graph_stats.node_count,
                report.graph_stats.edge_count,
                report.elapsed_ms
            );

            if !report.hotspots.is_empty() {
                println!("\nTop Structural Hotspots:");
                for spot in report.hotspots.iter().take(limit) {
                    println!(
                        "  • {:<48} [{}] score={} (syms={}, in={}, out={}, cfg={})",
                        spot.path,
                        spot.language,
                        spot.score,
                        spot.symbol_count,
                        spot.inbound_calls,
                        spot.outbound_calls,
                        spot.cfg_branches
                    );
                }
            }

            if !report.symbols.is_empty() {
                println!("\nExtracted Symbols (showing up to {limit}):");
                for sym in report.symbols.iter().take(limit) {
                    println!(
                        "  • {:<10} {} ({}:{})",
                        sym.kind, sym.qualified_name, sym.file_path, sym.line
                    );
                }
            }
        }
    }

    Ok(0)
}

/// Return sorted repository-relative paths with uncommitted modifications in git.
pub fn git_changed_files(repo_root: &Path) -> Vec<String> {
    let mut changed = BTreeSet::new();

    for args in [
        &["diff", "--name-only", "--diff-filter=ACMRTUXB"][..],
        &["diff", "--cached", "--name-only", "--diff-filter=ACMRTUXB"][..],
        &["ls-files", "--others", "--exclude-standard"][..],
    ] {
        if let Ok(output) = Command::new("git")
            .args(args)
            .current_dir(repo_root)
            .output()
        {
            if output.status.success() {
                for line in String::from_utf8_lossy(&output.stdout).lines() {
                    let normalized = line.trim().replace('\\', "/");
                    if !normalized.is_empty() {
                        changed.insert(normalized);
                    }
                }
            }
        }
    }

    changed.into_iter().collect()
}

/// Collect all supported source files under `repo_root` respecting `.gitignore`.
pub fn collect_repository_sources(repo_root: &Path) -> Vec<SourceFile> {
    let mut discovered: Vec<(String, String, PathBuf)> = Vec::new();

    let walker = WalkBuilder::new(repo_root)
        .hidden(true)
        .git_ignore(true)
        .git_global(true)
        .git_exclude(true)
        .add_custom_ignore_filename(".codeguardianignore")
        .filter_entry(|entry| !is_ignored_dir_name(entry.file_name().to_str().unwrap_or("")))
        .build();

    for entry in walker.flatten() {
        if !entry.file_type().is_some_and(|ft| ft.is_file()) {
            continue;
        }
        let abs_path = entry.into_path();
        let Ok(meta) = fs::metadata(&abs_path) else {
            continue;
        };
        if meta.len() > MAX_SOURCE_FILE_BYTES {
            continue;
        }

        let Some(language) = detect_kernel_language(&abs_path) else {
            continue;
        };

        let rel_path = abs_path
            .strip_prefix(repo_root)
            .unwrap_or(&abs_path)
            .to_string_lossy()
            .replace('\\', "/");
        if rel_path.is_empty() {
            continue;
        }

        discovered.push((rel_path, language, abs_path));
    }

    discovered.sort_by(|a, b| a.0.cmp(&b.0));

    let mut sources = Vec::with_capacity(discovered.len());
    for (path, language, abs_path) in discovered {
        if let Ok(content) = fs::read_to_string(&abs_path) {
            sources.push(SourceFile {
                path,
                language,
                content,
            });
        }
    }
    sources
}

/// Map a file extension to a `codeguardian-kernel` grammar name.
pub fn detect_kernel_language(path: &Path) -> Option<String> {
    let ext = path.extension()?.to_str()?.to_ascii_lowercase();
    let candidates: &[&str] = match ext.as_str() {
        "py" | "pyi" => &["python"],
        "tsx" => &["tsx", "typescript"],
        "ts" | "mts" | "cts" => &["typescript"],
        "jsx" => &["jsx", "javascript"],
        "js" | "mjs" | "cjs" => &["javascript"],
        "rs" => &["rust"],
        "go" => &["go"],
        "java" => &["java"],
        "c" | "h" => &["c"],
        "cpp" | "cc" | "cxx" | "hpp" | "hh" | "hxx" => &["cpp"],
        _ => return None,
    };

    for &name in candidates {
        if dispatch_by_name(name).is_some() {
            return Some(name.to_string());
        }
    }
    None
}

fn is_ignored_dir_name(name: &str) -> bool {
    matches!(
        name,
        ".git"
            | ".codeguardian"
            | ".venv"
            | "venv"
            | "__pycache__"
            | ".pytest_cache"
            | ".mypy_cache"
            | ".ruff_cache"
            | "node_modules"
            | "target"
            | "dist"
            | "build"
    )
}

fn parse_source_batch(sources: &[SourceFile]) -> Vec<Option<ParseResult>> {
    let mut results: Vec<Option<ParseResult>> = (0..sources.len()).map(|_| None).collect();
    let mut batch_indices = Vec::with_capacity(sources.len());
    let mut batch_inputs: Vec<(&dyn GrammarSource, &str)> = Vec::with_capacity(sources.len());

    for (idx, src) in sources.iter().enumerate() {
        if let Some(grammar) = dispatch_by_name(&src.language) {
            batch_indices.push(idx);
            batch_inputs.push((grammar, src.content.as_str()));
        }
    }

    if batch_inputs.is_empty() {
        return results;
    }

    match parse_files(&batch_inputs) {
        Ok(parsed_vec) => {
            for (slot, parsed) in batch_indices.into_iter().zip(parsed_vec) {
                results[slot] = Some(parsed);
            }
        }
        Err(_) => {
            for (slot, (grammar, content)) in batch_indices.into_iter().zip(batch_inputs) {
                if let Ok(parsed) = parse_file(grammar, content) {
                    results[slot] = Some(parsed);
                }
            }
        }
    }

    results
}

fn extract_ast_imports(arena: &AstArena, root: u32, source: &str) -> Vec<String> {
    let mut imports = BTreeSet::new();

    for node_id in arena.walk_preorder(root) {
        let Some(node) = arena.get(node_id) else {
            continue;
        };
        if !matches!(
            node.kind,
            NodeKind::Import | NodeKind::ImportFrom | NodeKind::Preprocessor
        ) {
            continue;
        }
        let start = node.start_byte as usize;
        let end = node.end_byte as usize;
        if start < end && end <= source.len() {
            if let Some(slice) = source.get(start..end) {
                let compact = slice
                    .lines()
                    .map(str::trim)
                    .filter(|l| !l.is_empty())
                    .collect::<Vec<_>>()
                    .join(" ");
                if !compact.is_empty() {
                    imports.insert(compact);
                }
            }
        }
    }

    imports.into_iter().collect()
}

fn symbol_kind_label(kind: SymbolKind) -> &'static str {
    match kind {
        SymbolKind::Function => "function",
        SymbolKind::Class => "class",
        SymbolKind::Method => "method",
        SymbolKind::Parameter => "parameter",
    }
}

fn compute_cpg_hotspots(
    sources: &[SourceFile],
    symbol_counts: &[usize],
    cpg: Option<&CodePropertyGraph>,
) -> (Vec<StructuralHotspot>, CpgGraphStats) {
    let mut stats = CpgGraphStats {
        file_count: sources.len(),
        ..CpgGraphStats::default()
    };

    let mut inbound_by_file: HashMap<u32, usize> = HashMap::new();
    let mut outbound_by_file: HashMap<u32, usize> = HashMap::new();
    let mut cfg_branches_by_file: HashMap<u32, usize> = HashMap::new();

    if let Some(graph) = cpg {
        stats.file_count = graph.file_count();

        let mut total_nodes = 0usize;
        let mut total_edges = 0usize;
        let mut call_edges = 0usize;
        let mut unresolved_calls = 0usize;

        for file_idx in 0..graph.file_count() {
            let file_id = file_idx as u32;
            let nodes = graph.nodes_in_file(file_id);
            total_nodes += nodes.len();

            for &node_id in nodes {
                for &edge_id in graph.edges_from(node_id) {
                    let Some(edge) = graph.edge(edge_id) else {
                        continue;
                    };
                    total_edges += 1;

                    match edge.kind {
                        EdgeKind::Call => {
                            call_edges += 1;
                            *outbound_by_file.entry(file_id).or_insert(0) += 1;
                            if edge.dst == NO_NODE {
                                unresolved_calls += 1;
                            } else if let Some(dst_node) = graph.node(edge.dst) {
                                if dst_node.file_id != file_id {
                                    *inbound_by_file.entry(dst_node.file_id).or_insert(0) += 1;
                                }
                            }
                        }
                        EdgeKind::CfgTrue
                        | EdgeKind::CfgFalse
                        | EdgeKind::CfgLoopBack
                        | EdgeKind::CfgException
                        | EdgeKind::ControlDependence => {
                            *cfg_branches_by_file.entry(file_id).or_insert(0) += 1;
                        }
                        _ => {}
                    }
                }
            }
        }

        stats.node_count = total_nodes;
        stats.edge_count = total_edges;
        stats.call_edge_count = call_edges;
        stats.unresolved_call_count = unresolved_calls;
    }

    let mut hotspots = Vec::with_capacity(sources.len());
    for (idx, source) in sources.iter().enumerate() {
        let file_id = idx as u32;
        let sym_count = symbol_counts.get(idx).copied().unwrap_or(0);
        let inbound = inbound_by_file.get(&file_id).copied().unwrap_or(0);
        let outbound = outbound_by_file.get(&file_id).copied().unwrap_or(0);
        let cfg_branches = cfg_branches_by_file.get(&file_id).copied().unwrap_or(0);

        let raw_score = (inbound as u32)
            .saturating_mul(6)
            .saturating_add((cfg_branches as u32).saturating_mul(2))
            .saturating_add((sym_count as u32).saturating_mul(2))
            .saturating_add(outbound as u32);
        let score = raw_score.min(100);

        if sym_count > 0 || inbound > 0 || outbound > 0 || cfg_branches > 0 {
            hotspots.push(StructuralHotspot {
                path: source.path.clone(),
                language: source.language.clone(),
                symbol_count: sym_count,
                inbound_calls: inbound,
                outbound_calls: outbound,
                cfg_branches,
                score,
            });
        }
    }

    hotspots.sort_by(|a, b| {
        b.score
            .cmp(&a.score)
            .then_with(|| b.inbound_calls.cmp(&a.inbound_calls))
            .then_with(|| a.path.cmp(&b.path))
    });

    (hotspots, stats)
}

fn apply_target_filter(report: &mut ReconReport, filter: &str) {
    let needle = filter.replace('\\', "/").to_ascii_lowercase();

    report
        .files
        .retain(|f| f.path.to_ascii_lowercase().contains(&needle));
    report.symbols.retain(|s| {
        s.file_path.to_ascii_lowercase().contains(&needle)
            || s.qualified_name.to_ascii_lowercase().contains(&needle)
    });
    report
        .hotspots
        .retain(|h| h.path.to_ascii_lowercase().contains(&needle));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recon_indexes_python_and_rust_via_kernel_cpg() {
        let dir = std::env::temp_dir().join(format!("cg-recon-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");

        fs::write(
            dir.join("service.py"),
            "import os\n\ndef compute_total(items):\n    if not items:\n        return 0\n    return sum(items)\n",
        )
        .expect("write python file");

        fs::write(
            dir.join("caller.py"),
            "from service import compute_total\n\ndef run_batch(xs):\n    return compute_total(xs)\n",
        )
        .expect("write caller file");

        let report = run_recon(&dir);
        assert_eq!(report.files.len(), 2);
        assert!(report
            .symbols
            .iter()
            .any(|s| s.qualified_name == "compute_total" && s.kind == "function"));
        assert!(report
            .symbols
            .iter()
            .any(|s| s.qualified_name == "run_batch" && s.kind == "function"));
        assert!(report.graph_stats.node_count > 0);
        assert!(report.graph_stats.edge_count > 0);
        assert!(!report.hotspots.is_empty());

        let _ = fs::remove_dir_all(&dir);
    }
}
