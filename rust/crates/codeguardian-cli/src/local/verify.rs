//! Deterministic local syntax, lint, and test verification gates with structured diagnostics.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::{Duration, Instant};

use anyhow::Result;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::process::Command;
use tokio::time::timeout;

use crate::cli::{OutputMode, VerifyArgs};
use crate::daemon::resolve_python_executable;
use crate::local::recon::git_changed_files;

/// Individual structured diagnostic parsed from compiler, linter, or test output.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DiagnosticItem {
    pub gate: String,
    pub severity: String,
    pub file: Option<String>,
    pub line: Option<usize>,
    pub column: Option<usize>,
    pub code: Option<String>,
    pub message: String,
}

/// Execution result of a single deterministic verification gate.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GateResult {
    pub name: String,
    pub stage: String,
    pub command: String,
    pub working_dir: String,
    pub passed: bool,
    pub skipped: bool,
    pub exit_code: i32,
    pub duration_ms: u64,
    pub summary: String,
    pub output_excerpt: String,
}

/// Aggregated verification report across all detected language toolchains.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct VerifyReport {
    pub repo_root: String,
    pub passed: bool,
    pub target: Option<String>,
    pub changed_only: bool,
    pub skip_tests: bool,
    pub gates: Vec<GateResult>,
    pub diagnostics: Vec<DiagnosticItem>,
    pub elapsed_ms: u64,
}

#[derive(Debug, Clone)]
struct PlannedGate {
    name: String,
    stage: &'static str,
    program: PathBuf,
    args: Vec<String>,
    working_dir: PathBuf,
}

/// Run all applicable deterministic syntax, lint, and test gates for `repo`.
pub async fn run_verify(args: &VerifyArgs, repo: &Path) -> VerifyReport {
    let started = Instant::now();
    let repo_root = fs::canonicalize(repo).unwrap_or_else(|_| repo.to_path_buf());
    let gate_timeout = Duration::from_secs(args.timeout.max(1));

    let changed_files = if args.changed {
        git_changed_files(&repo_root)
    } else {
        Vec::new()
    };

    if args.changed && changed_files.is_empty() && args.target.is_none() {
        return VerifyReport {
            repo_root: repo_root.display().to_string(),
            passed: true,
            target: None,
            changed_only: true,
            skip_tests: args.skip_tests,
            gates: vec![GateResult {
                name: "git-diff-scope".to_string(),
                stage: "scope".to_string(),
                command: "git status --porcelain".to_string(),
                working_dir: repo_root.display().to_string(),
                passed: true,
                skipped: true,
                exit_code: 0,
                duration_ms: 0,
                summary: "No uncommitted changes detected; verification gates skipped.".to_string(),
                output_excerpt: String::new(),
            }],
            diagnostics: Vec::new(),
            elapsed_ms: started.elapsed().as_millis() as u64,
        };
    }

    let planned = plan_gates(&repo_root, args, &changed_files);
    let mut gates = Vec::with_capacity(planned.len());
    let mut diagnostics = Vec::new();
    let mut all_passed = true;

    for spec in planned {
        let effective_timeout = if spec.name.starts_with("rust-") {
            gate_timeout.max(Duration::from_secs(600))
        } else {
            gate_timeout
        };
        let result = execute_gate(&spec, effective_timeout).await;
        if !result.passed && !result.skipped {
            all_passed = false;
            diagnostics.extend(parse_gate_diagnostics(&result));
        }
        gates.push(result);
    }

    VerifyReport {
        repo_root: repo_root.display().to_string(),
        passed: all_passed,
        target: args.target.clone(),
        changed_only: args.changed,
        skip_tests: args.skip_tests,
        gates,
        diagnostics,
        elapsed_ms: started.elapsed().as_millis() as u64,
    }
}

/// Execute `cg verify` and emit human, JSON, SARIF, or quiet output.
pub async fn handle_verify(args: &VerifyArgs, repo: &Path, mode: OutputMode) -> Result<i32> {
    let report = run_verify(args, repo).await;

    match mode {
        OutputMode::Json => {
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
        OutputMode::Sarif => {
            let sarif = render_verify_sarif(&report);
            println!("{}", serde_json::to_string_pretty(&sarif)?);
        }
        OutputMode::Quiet => {
            let passed_count = report.gates.iter().filter(|g| g.passed).count();
            println!(
                "passed={} gates={}/{} diagnostics={} elapsed_ms={}",
                report.passed,
                passed_count,
                report.gates.len(),
                report.diagnostics.len(),
                report.elapsed_ms
            );
        }
        OutputMode::Human => {
            let status_label = if report.passed { "PASSED" } else { "FAILED" };
            println!(
                "Verification Gates: {} | gates={} | diagnostics={} | {}ms",
                status_label,
                report.gates.len(),
                report.diagnostics.len(),
                report.elapsed_ms
            );

            for gate in &report.gates {
                let badge = if gate.skipped {
                    "SKIP"
                } else if gate.passed {
                    "PASS"
                } else {
                    "FAIL"
                };
                println!(
                    "  [{badge}] {:<20} ({:<6} | {:>5}ms)  {}",
                    gate.name, gate.stage, gate.duration_ms, gate.summary
                );
            }

            if !report.diagnostics.is_empty() {
                println!("\nDiagnostics:");
                for diag in report.diagnostics.iter().take(25) {
                    let loc = match (&diag.file, diag.line, diag.column) {
                        (Some(f), Some(l), Some(c)) => format!("{f}:{l}:{c}: "),
                        (Some(f), Some(l), None) => format!("{f}:{l}: "),
                        (Some(f), None, _) => format!("{f}: "),
                        _ => String::new(),
                    };
                    let code_tag = diag
                        .code
                        .as_deref()
                        .map(|c| format!("[{c}] "))
                        .unwrap_or_default();
                    println!("  • [{}] {}{}{}", diag.gate, loc, code_tag, diag.message);
                }
            }
        }
    }

    Ok(if report.passed { 0 } else { 1 })
}

fn plan_gates(repo_root: &Path, args: &VerifyArgs, changed_files: &[String]) -> Vec<PlannedGate> {
    let mut gates = Vec::new();
    let target_norm = args
        .target
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| s.replace('\\', "/"));

    let touches_python = target_norm
        .as_deref()
        .map(|t| t.starts_with("python") || t.ends_with(".py") || t.ends_with(".pyi"))
        .unwrap_or_else(|| {
            if args.changed {
                changed_files
                    .iter()
                    .any(|f| f.ends_with(".py") || f.ends_with(".pyi"))
            } else {
                repo_root.join("pyproject.toml").is_file() || repo_root.join("python").is_dir()
            }
        });

    let cargo_dir = if repo_root.join("rust/Cargo.toml").is_file() {
        Some(repo_root.join("rust"))
    } else if repo_root.join("Cargo.toml").is_file() {
        Some(repo_root.to_path_buf())
    } else {
        None
    };

    let touches_rust = target_norm
        .as_deref()
        .map(|t| t.starts_with("rust") || t.ends_with(".rs") || t.ends_with("Cargo.toml"))
        .unwrap_or_else(|| {
            if args.changed {
                changed_files
                    .iter()
                    .any(|f| f.ends_with(".rs") || f.ends_with("Cargo.toml"))
            } else {
                cargo_dir.is_some()
            }
        });

    if touches_python {
        let py_bin = resolve_python_executable(repo_root);
        let py_targets = resolve_python_targets(repo_root, target_norm.as_deref(), changed_files);

        if !py_targets.is_empty() {
            let mut compile_args =
                vec!["-m".to_string(), "compileall".to_string(), "-q".to_string()];
            compile_args.extend(py_targets.iter().cloned());
            gates.push(PlannedGate {
                name: "python-syntax".to_string(),
                stage: "syntax",
                program: py_bin.clone(),
                args: compile_args,
                working_dir: repo_root.to_path_buf(),
            });

            if let Some(ruff_bin) = resolve_venv_tool(&py_bin, "ruff") {
                let mut ruff_args =
                    vec!["check".to_string(), "--output-format=concise".to_string()];
                ruff_args.extend(py_targets.iter().cloned());
                gates.push(PlannedGate {
                    name: "python-ruff".to_string(),
                    stage: "lint",
                    program: ruff_bin,
                    args: ruff_args,
                    working_dir: repo_root.to_path_buf(),
                });
            }
        }

        if !args.skip_tests && has_python_tests(repo_root) {
            let mut pytest_args = vec![
                "-m".to_string(),
                "pytest".to_string(),
                "-q".to_string(),
                "--tb=short".to_string(),
            ];
            let explicit_test_target = target_norm
                .as_ref()
                .filter(|t| t.contains("test") && repo_root.join(t.as_str()).exists())
                .cloned();
            if let Some(t) = explicit_test_target {
                pytest_args.push(t);
            } else {
                for dir in ["tests/unit", "tests/contracts", "tests/integration"] {
                    if repo_root.join(dir).is_dir() {
                        pytest_args.push(dir.to_string());
                    }
                }
            }
            gates.push(PlannedGate {
                name: "python-pytest".to_string(),
                stage: "test",
                program: py_bin,
                args: pytest_args,
                working_dir: repo_root.to_path_buf(),
            });
        }
    }

    if touches_rust {
        if let Some(workspace_dir) = cargo_dir {
            let scope: Vec<String> = match cargo_package_for_target(target_norm.as_deref()) {
                Some(pkg) => vec!["-p".to_string(), pkg],
                None => vec!["--workspace".to_string()],
            };
            let mut check_args = vec!["check".to_string()];
            check_args.extend(scope.iter().cloned());
            check_args.push("--message-format=short".to_string());
            gates.push(PlannedGate {
                name: "rust-cargo-check".to_string(),
                stage: "syntax",
                program: PathBuf::from("cargo"),
                args: check_args,
                working_dir: workspace_dir.clone(),
            });
            let mut clippy_args = vec!["clippy".to_string()];
            clippy_args.extend(scope.iter().cloned());
            clippy_args.extend([
                "--all-targets".to_string(),
                "--message-format=short".to_string(),
                "--".to_string(),
                "-D".to_string(),
                "warnings".to_string(),
            ]);
            gates.push(PlannedGate {
                name: "rust-cargo-clippy".to_string(),
                stage: "lint",
                program: PathBuf::from("cargo"),
                args: clippy_args,
                working_dir: workspace_dir.clone(),
            });
            if !args.skip_tests {
                let mut test_args = vec!["test".to_string()];
                test_args.extend(scope.iter().cloned());
                test_args.extend(["--".to_string(), "--quiet".to_string()]);
                gates.push(PlannedGate {
                    name: "rust-cargo-test".to_string(),
                    stage: "test",
                    program: PathBuf::from("cargo"),
                    args: test_args,
                    working_dir: workspace_dir,
                });
            }
        }
    }
    gates
}

fn cargo_package_for_target(target: Option<&str>) -> Option<String> {
    let normalized = target?.replace('\\', "/");
    let rest = normalized.strip_prefix("rust/crates/")?;
    let crate_name = rest.split('/').next()?;
    (!crate_name.is_empty()).then(|| crate_name.to_string())
}

fn resolve_python_targets(
    repo_root: &Path,
    target: Option<&str>,
    changed_files: &[String],
) -> Vec<String> {
    if let Some(t) = target {
        let candidate = repo_root.join(t);
        if candidate.exists() {
            return vec![t.to_string()];
        }
    }

    if !changed_files.is_empty() {
        let py_changed: Vec<String> = changed_files
            .iter()
            .filter(|f| (f.ends_with(".py") || f.ends_with(".pyi")) && repo_root.join(f).is_file())
            .cloned()
            .collect();
        return py_changed;
    }

    let mut defaults = Vec::new();
    for dir_name in ["python", "src", "tests"] {
        if repo_root.join(dir_name).is_dir() {
            defaults.push(dir_name.to_string());
        }
    }
    defaults
}

fn has_python_tests(repo_root: &Path) -> bool {
    repo_root.join("tests").is_dir() || repo_root.join("python/tests").is_dir()
}

fn resolve_venv_tool(py_bin: &Path, tool_name: &str) -> Option<PathBuf> {
    let bin_dir = py_bin.parent()?;
    #[cfg(unix)]
    let candidate = bin_dir.join(tool_name);
    #[cfg(windows)]
    let candidate = bin_dir.join(format!("{tool_name}.exe"));

    if candidate.is_file() {
        Some(candidate)
    } else {
        None
    }
}

async fn execute_gate(spec: &PlannedGate, gate_timeout: Duration) -> GateResult {
    let started = Instant::now();
    let cmd_display = if spec.args.is_empty() {
        spec.program.display().to_string()
    } else {
        format!("{} {}", spec.program.display(), spec.args.join(" "))
    };

    let mut cmd = Command::new(&spec.program);
    cmd.args(&spec.args)
        .current_dir(&spec.working_dir)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    let run_res = timeout(gate_timeout, cmd.output()).await;
    let duration_ms = started.elapsed().as_millis() as u64;

    match run_res {
        Err(_) => GateResult {
            name: spec.name.clone(),
            stage: spec.stage.to_string(),
            command: cmd_display,
            working_dir: spec.working_dir.display().to_string(),
            passed: false,
            skipped: false,
            exit_code: 124,
            duration_ms,
            summary: format!("Timed out after {}s", gate_timeout.as_secs()),
            output_excerpt: String::new(),
        },
        Ok(Err(err)) => {
            if err.kind() == std::io::ErrorKind::NotFound {
                GateResult {
                    name: spec.name.clone(),
                    stage: spec.stage.to_string(),
                    command: cmd_display,
                    working_dir: spec.working_dir.display().to_string(),
                    passed: true,
                    skipped: true,
                    exit_code: 0,
                    duration_ms,
                    summary: format!("Tool `{}` not installed; skipped", spec.program.display()),
                    output_excerpt: String::new(),
                }
            } else {
                GateResult {
                    name: spec.name.clone(),
                    stage: spec.stage.to_string(),
                    command: cmd_display,
                    working_dir: spec.working_dir.display().to_string(),
                    passed: false,
                    skipped: false,
                    exit_code: 127,
                    duration_ms,
                    summary: format!("Failed to spawn gate: {err}"),
                    output_excerpt: String::new(),
                }
            }
        }
        Ok(Ok(out)) => {
            let exit_code = out.status.code().unwrap_or(1);
            let passed = out.status.success();
            let stdout = String::from_utf8_lossy(&out.stdout);
            let stderr = String::from_utf8_lossy(&out.stderr);
            let merged = combine_streams(&stdout, &stderr);
            if !passed && merged.contains("No module named pytest") {
                return GateResult {
                    name: spec.name.clone(),
                    stage: spec.stage.to_string(),
                    command: cmd_display,
                    working_dir: spec.working_dir.display().to_string(),
                    passed: true,
                    skipped: true,
                    exit_code: 0,
                    duration_ms,
                    summary: "pytest not installed in gate interpreter; skipped".to_string(),
                    output_excerpt: String::new(),
                };
            }
            let excerpt = tail_lines(&merged, 40);
            let summary = if passed {
                first_meaningful_line(&merged).unwrap_or_else(|| "All checks passed".to_string())
            } else {
                first_meaningful_line(&merged)
                    .unwrap_or_else(|| format!("Exited with status {exit_code}"))
            };

            GateResult {
                name: spec.name.clone(),
                stage: spec.stage.to_string(),
                command: cmd_display,
                working_dir: spec.working_dir.display().to_string(),
                passed,
                skipped: false,
                exit_code,
                duration_ms,
                summary,
                output_excerpt: excerpt,
            }
        }
    }
}

fn combine_streams(stdout: &str, stderr: &str) -> String {
    match (stdout.trim().is_empty(), stderr.trim().is_empty()) {
        (true, true) => String::new(),
        (false, true) => stdout.trim().to_string(),
        (true, false) => stderr.trim().to_string(),
        (false, false) => format!("{}\n{}", stdout.trim(), stderr.trim()),
    }
}

fn tail_lines(text: &str, max_lines: usize) -> String {
    let lines: Vec<&str> = text.lines().collect();
    let start = lines.len().saturating_sub(max_lines);
    lines[start..].join("\n")
}

fn first_meaningful_line(text: &str) -> Option<String> {
    text.lines()
        .map(str::trim)
        .find(|line| !line.is_empty() && !line.starts_with("---"))
        .map(|s| s.chars().take(140).collect())
}

fn parse_gate_diagnostics(gate: &GateResult) -> Vec<DiagnosticItem> {
    let mut items = Vec::new();

    for raw_line in gate.output_excerpt.lines() {
        let line = raw_line.trim();
        if line.is_empty() {
            continue;
        }
        if let Some(parsed) = parse_colon_diagnostic(&gate.name, line) {
            items.push(parsed);
        }
    }

    if items.is_empty() {
        items.push(DiagnosticItem {
            gate: gate.name.clone(),
            severity: "error".to_string(),
            file: None,
            line: None,
            column: None,
            code: None,
            message: gate.summary.clone(),
        });
    }

    items.truncate(50);
    items
}

fn parse_colon_diagnostic(gate_name: &str, line: &str) -> Option<DiagnosticItem> {
    // Matches `path/to/file.ext:42:10: error[E0425]: message` or `path/file.py:12:5: F401 unused`
    let (file_part, rest1) = line.split_once(':')?;
    if file_part.is_empty() || file_part.contains(' ') {
        return None;
    }
    let (line_str, rest2) = rest1.split_once(':')?;
    let line_num: usize = line_str.trim().parse().ok()?;

    let (col_num, msg_part) = if let Some((col_str, after_col)) = rest2.split_once(':') {
        if let Ok(col) = col_str.trim().parse::<usize>() {
            (Some(col), after_col.trim())
        } else {
            (None, rest2.trim())
        }
    } else {
        (None, rest2.trim())
    };

    if msg_part.is_empty() {
        return None;
    }

    let severity = if msg_part.to_ascii_lowercase().starts_with("warning") {
        "warning"
    } else {
        "error"
    };

    let code = extract_diagnostic_code(msg_part);

    Some(DiagnosticItem {
        gate: gate_name.to_string(),
        severity: severity.to_string(),
        file: Some(file_part.replace('\\', "/")),
        line: Some(line_num),
        column: col_num,
        code,
        message: msg_part.to_string(),
    })
}

fn extract_diagnostic_code(msg: &str) -> Option<String> {
    if let Some(start) = msg.find('[') {
        if let Some(end_rel) = msg[start + 1..].find(']') {
            let candidate = msg[start + 1..start + 1 + end_rel].trim();
            if !candidate.is_empty() && candidate.len() <= 16 {
                return Some(candidate.to_string());
            }
        }
    }
    let first_tok = msg.split_whitespace().next()?;
    if first_tok.len() >= 2
        && first_tok.len() <= 10
        && first_tok.chars().next()?.is_ascii_uppercase()
        && first_tok.chars().all(|c| c.is_ascii_alphanumeric())
    {
        return Some(first_tok.to_string());
    }
    None
}

fn render_verify_sarif(report: &VerifyReport) -> Value {
    let results: Vec<Value> = report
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

    json!({
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {
                "driver": {
                    "name": "codeguardian-verify",
                    "version": env!("CARGO_PKG_VERSION"),
                }
            },
            "results": results,
        }]
    })
}
