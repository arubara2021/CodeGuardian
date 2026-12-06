//! Entrypoint for `cg` and `codeguardian` binaries:
//! - Branded scrollback splash on bare invocation and `-h` / `--help`
//! - Sub-10ms native Rust execution for `recon`, `blast`, `verify`, `audit`, and `status`
//! - Subprocess handoff to `codeguardian-tui` (the only full-screen surface)
//! - Async WebSocket JSON-RPC routing (`ws://127.0.0.1:48910`) for agentic runs, skills, and config

mod cli;
mod daemon;
mod inline;
mod local;
mod rpc;
#[allow(dead_code)]
mod theme;

use std::env;
use std::fs;
use std::io::{self, IsTerminal};
use std::process::{Command, ExitCode};
use std::time::Duration;

use anyhow::{Context, Result};
use clap::error::ErrorKind;
use clap::{CommandFactory, Parser};
use crossterm::terminal;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use tokio::time::MissedTickBehavior;

use crate::cli::{
    AccountArgs, CheckArgs, Cli, Commands, ConfigAction, GlobalOpts, McpArgs, OutputMode,
    PauseArgs, ResumeArgs, RunArgs, SkillAction, StateArgs, TuiArgs,
};
use crate::daemon::{ensure_daemon_running, handle_daemon_command, resolve_python_executable};
use crate::inline::{Capabilities, InlineRenderer};
use crate::local::{handle_local_check, try_dispatch_local};
use crate::rpc::{DaemonRpcClient, RpcStreamEvent};

pub async fn run() -> ExitCode {
    if is_top_level_help_request() {
        render_branded_top_level_help();
        return ExitCode::SUCCESS;
    }
    let cli = match Cli::try_parse() {
        Ok(mut parsed) => {
            if let Some(command) = &mut parsed.command {
                command.normalize_targets();
            }
            parsed
        }
        Err(err) => {
            let is_help_or_version = matches!(
                err.kind(),
                ErrorKind::DisplayHelp | ErrorKind::DisplayVersion
            );
            let _ = err.print();
            return if is_help_or_version {
                ExitCode::SUCCESS
            } else {
                ExitCode::from(2)
            };
        }
    };
    match run_entrypoint(cli).await {
        Ok(code) => ExitCode::from((code.clamp(0, 255)) as u8),
        Err(err) => {
            eprintln!("error: {err:#}");
            ExitCode::from(exit_code_for_error(&err) as u8)
        }
    }
}

async fn run_entrypoint(cli: Cli) -> Result<i32> {
    let opts = cli.global;
    let Some(command) = cli.command.map(Commands::normalize_swarm) else {
        // Bare invocation prints the branded splash once to scrollback and
        // exits. The full-screen control plane lives exclusively in `cg tui`;
        // the CLI never enters the alternate screen or raw mode here.
        render_branded_top_level_help();
        return Ok(0);
    };

    // 1. Fast native Rust deterministic commands (`recon`, `blast`, `verify`, `audit`, `status`, offline `check`)
    if let Some(local_result) = try_dispatch_local(&command, &opts).await {
        return local_result;
    }

    // 2. Subprocess handoff to existing Ratatui TUI binary
    if let Commands::Tui(tui_args) = &command {
        return run_tui_handoff(tui_args, &opts).await;
    }

    // 3. Background daemon lifecycle management (`start`, `stop`, `restart`, `status`, `logs`)
    if let Commands::Daemon(daemon_args) = &command {
        return handle_daemon_command(&daemon_args.action, &opts).await;
    }

    // 4. Daemon-backed WebSocket JSON-RPC subcommands (`check`, `run`, `resume`, `pause`, `state`, `skill`, `config`)
    match command {
        Commands::Check(args) => execute_rpc_check(&args, &opts).await,
        Commands::Run(args) => execute_rpc_run(&args, &opts).await,
        Commands::Resume(args) => execute_rpc_resume(&args, &opts).await,
        Commands::Pause(args) => execute_rpc_pause(&args, &opts).await,
        Commands::State(args) => execute_rpc_state(&args, &opts).await,
        Commands::Skill(args) => execute_rpc_skill(&args.action, &opts).await,
        Commands::Config(args) => execute_rpc_config(args.global, &args.action, &opts).await,
        Commands::Account(args) => execute_rpc_account(&args, &opts).await,
        Commands::Mcp(args) => execute_mcp_serve(&args, &opts).await,
        _ => unreachable!("all command variants handled above"),
    }
}

fn is_top_level_help_request() -> bool {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() {
        return false;
    }
    let has_help = args.iter().any(|a| a == "-h" || a == "--help");
    if !has_help {
        return false;
    }
    // True only when no subcommand token precedes `-h`/`--help`
    !args.iter().any(|a| !a.starts_with('-'))
}

/// Emit the branded splash on an interactive TTY, or structured plain help on
/// any non-TTY sink. Capability detection is centralized so the bare-`cg`
/// path and the explicit `-h` / `--help` path render identically.
fn render_branded_top_level_help() {
    let cmd = Cli::command();
    let tty = io::stdout().is_terminal();
    let mut caps = inline::Capabilities::detect();
    if !tty {
        caps.live = false;
        caps.color = inline::ansi::ColorMode::Plain;
    }
    let (cols, rows) = terminal::size().unwrap_or((100, 24));
    let width = usize::from(cols).max(40);
    let height = usize::from(rows).max(20);
    let output = if tty && caps.color != inline::ansi::ColorMode::Plain {
        inline::help::render(&cmd, width, height, caps.unicode, caps.color)
    } else {
        inline::help::plain_help(&cmd)
    };
    print!("{output}");
}

async fn run_tui_handoff(args: &TuiArgs, opts: &GlobalOpts) -> Result<i32> {
    let repo_root = fs::canonicalize(&opts.repo).unwrap_or_else(|_| opts.repo.clone());
    if !args.no_auto_start && !opts.no_daemon {
        let _ = ensure_daemon_running(opts, false).await;
    }
    let cargo_dir = if repo_root.join("rust/Cargo.toml").is_file() {
        repo_root.join("rust")
    } else {
        repo_root.clone()
    };
    if args.build {
        let build_status = Command::new("cargo")
            .args(["build", "-p", "codeguardian-tui"])
            .current_dir(&cargo_dir)
            .status()
            .context("failed to build codeguardian-tui")?;
        if !build_status.success() {
            return Ok(build_status.code().unwrap_or(1));
        }
    }
    let mut bin_path = args.tui_bin.clone();
    if bin_path.is_none() {
        if let Ok(current_exe) = env::current_exe() {
            if let Some(dir) = current_exe.parent() {
                #[cfg(unix)]
                let sibling = dir.join("codeguardian-tui");
                #[cfg(windows)]
                let sibling = dir.join("codeguardian-tui.exe");
                if sibling.is_file() {
                    bin_path = Some(sibling);
                }
            }
        }
    }
    let mut cmd = if let Some(ref exe) = bin_path {
        Command::new(exe)
    } else {
        let mut cargo_cmd = Command::new("cargo");
        cargo_cmd
            .args(["run", "-q", "-p", "codeguardian-tui", "--"])
            .current_dir(&cargo_dir);
        cargo_cmd
    };
    cmd.args(["--repo", &repo_root.display().to_string()]);
    cmd.args([
        "--lockfile",
        &opts.resolved_lockfile().display().to_string(),
    ]);
    // Forward an endpoint override only when the operator actually asked for
    // one; otherwise the TUI follows authoritative lockfile discovery.
    if explicit_daemon_endpoint() {
        cmd.args(["--host", &opts.host, "--port", &opts.port.to_string()]);
    }
    if let Some(ref run_id) = args.run_id {
        cmd.args(["--run-id", run_id]);
    }
    let status = cmd.status().context("failed to launch codeguardian-tui")?;
    Ok(status.code().unwrap_or(0))
}

/// True when the operator explicitly chose a daemon endpoint via `--host`,
/// `--port`, `CODEGUARDIAN_HOST`, or `CODEGUARDIAN_PORT`.
fn explicit_daemon_endpoint() -> bool {
    if env::var("CODEGUARDIAN_HOST").is_ok_and(|v| !v.trim().is_empty())
        || env::var("CODEGUARDIAN_PORT").is_ok_and(|v| !v.trim().is_empty())
    {
        return true;
    }
    env::args().skip(1).any(|arg| {
        arg == "--host"
            || arg == "--port"
            || arg.starts_with("--host=")
            || arg.starts_with("--port=")
    })
}

async fn execute_rpc_check(args: &CheckArgs, opts: &GlobalOpts) -> Result<i32> {
    let local_rc = handle_local_check(args, opts).await?;
    if !args.fix || local_rc == 0 {
        return Ok(local_rc);
    }
    let repo_root = fs::canonicalize(&opts.repo).unwrap_or_else(|_| opts.repo.clone());
    let target = resolve_rpc_target(
        args.target.as_deref(),
        args.directive.as_deref(),
        &repo_root,
    );
    let directive = resolve_rpc_directive(args.directive.as_deref(), &target, true);
    let run_args = RunArgs {
        directive: vec![directive],
        target: Some(target),
        band_override: None,
        budget_usd: None,
        mode: "legacy".to_string(),
        verify: true,
        no_verify: false,
        apply: false,
        detach: false,
        recon_only: false,
        no_estimate: false,
    };
    execute_rpc_run(&run_args, opts).await
}

async fn execute_rpc_run(args: &RunArgs, opts: &GlobalOpts) -> Result<i32> {
    let repo_root = fs::canonicalize(&opts.repo).unwrap_or_else(|_| opts.repo.clone());
    let mode = opts.output_mode();
    if args.recon_only {
        let recon_args = crate::cli::ReconArgs {
            target: args.target.clone(),
            limit: 25,
            target_flag: None,
        };
        return crate::local::recon::handle_recon(&recon_args, &repo_root, mode);
    }
    let directive = args.directive_text();
    let target = resolve_rpc_target(args.target.as_deref(), Some(&directive), &repo_root);
    let directive = resolve_rpc_directive(Some(&directive), &target, args.apply);
    let workflow_mode = resolve_rpc_workflow_mode(&args.mode);
    let apply = if args.mode.trim().eq_ignore_ascii_case("audit") {
        false
    } else if args.mode.trim().eq_ignore_ascii_case("swarm") {
        true
    } else {
        args.apply
    };
    let posture = {
        let m = args.mode.trim().to_ascii_lowercase();
        if m == "legacy" {
            if apply {
                "swarm".to_string()
            } else {
                "audit".to_string()
            }
        } else {
            m
        }
    };
    let mut client = DaemonRpcClient::connect_or_spawn(opts).await?;
    let params = json!({
        "repo": repo_root.display().to_string(),
        "directive": directive,
        "target": target,
        "band_override": args.band_override.map(|b| b.as_str()),
        "budget_usd": args.budget_usd,
        "mode": workflow_mode,
        "posture": posture.clone(),
        "verify": args.verify && !args.no_verify,
        "apply": apply,
        "detach": args.detach,
        "recon_only": args.recon_only,
    });
    let latency_ms = {
        let t = std::time::Instant::now();
        let _ = client.ping().await;
        t.elapsed().as_secs_f64() * 1000.0
    };
    let context = crate::inline::RunContext {
        target: Some(target.clone()),
        posture: Some(posture.clone()),
        risk_score: None,
        band: None,
        daemon_latency_ms: Some(latency_ms),
    };

    // Plug 1: read-only blast analysis runs in the background so the first
    // rendered frame never waits on CPG construction. Results arrive through
    // the UI control channel and update the live tree in place.
    let (ui_tx, ui_rx) = tokio::sync::mpsc::unbounded_channel::<crate::inline::UiControl>();
    if mode == OutputMode::Human && !opts.no_daemon {
        let blast_repo = repo_root.clone();
        let blast_target = target.clone();
        let blast_posture = posture.clone();
        let blast_tx = ui_tx.clone();
        tokio::task::spawn_blocking(move || {
            let report = crate::local::blast::compute_blast_radius(
                &blast_repo,
                Some(&blast_target),
                None,
                4,
                None,
            );
            let extras = crate::inline::rows::RowExtras {
                blast_crates: Some(report.resolved_targets.len()),
                blast_chain: report
                    .impacted
                    .iter()
                    .take(3)
                    .map(|c| {
                        c.qualified_name
                            .split("::")
                            .last()
                            .unwrap_or(&c.qualified_name)
                            .to_string()
                    })
                    .collect(),
                ..Default::default()
            };
            let _ = blast_tx.send(crate::inline::UiControl::Extras(extras));
            let updated_context = crate::inline::RunContext {
                target: Some(blast_target),
                posture: Some(blast_posture),
                risk_score: Some(report.risk_score),
                band: Some(report.effective_band.as_str().to_string()),
                daemon_latency_ms: Some(latency_ms),
            };
            let _ = blast_tx.send(crate::inline::UiControl::Context(updated_context));
        });
    }

    let res = if args.detach {
        client.start_run(params, None).await
    } else {
        stream_rpc_run(
            &mut client,
            "run.start",
            params,
            opts,
            context,
            Some(ui_rx),
            Some(ui_tx),
        )
        .await
    };
    client.close().await;
    let payload = res?;
    emit_rpc_result("Run", &payload, mode)?;
    Ok(exit_code_for_payload(&payload))
}

async fn execute_rpc_resume(args: &ResumeArgs, opts: &GlobalOpts) -> Result<i32> {
    let mode = opts.output_mode();
    let mut client = DaemonRpcClient::connect_or_spawn(opts).await?;
    let run_id = match args.run_id.clone() {
        Some(id) => id,
        None => {
            let listed = client.list_runs(None, 20).await?;
            listed
                .get("runs")
                .and_then(Value::as_array)
                .and_then(|runs| {
                    runs.iter().find(|run| {
                        matches!(
                            run.get("status").and_then(Value::as_str),
                            Some("paused" | "interrupted")
                        )
                    })
                })
                .and_then(|run| run.get("run_id"))
                .and_then(Value::as_str)
                .map(str::to_string)
                .ok_or_else(|| {
                    anyhow::anyhow!(
                        "no paused or interrupted run found to resume; pass an explicit run id"
                    )
                })?
        }
    };
    let projection = client
        .get_run_projection(&run_id)
        .await?
        .get("projection")
        .cloned()
        .unwrap_or(Value::Null);
    let pending = projection
        .get("pending_interrupt")
        .filter(|value| !value.is_null());
    if pending.is_none() {
        let status = projection
            .get("status")
            .and_then(Value::as_str)
            .unwrap_or("");
        if matches!(status, "completed" | "failed" | "cancelled" | "stopped") {
            anyhow::bail!(
                "run {run_id} is {status}; only paused or interrupted runs can resume \
                 (use `cg run` to start new work)"
            );
        }
        if args.approve || args.reject {
            anyhow::bail!("run {run_id} has no pending interrupt to resolve");
        }
    }
    let payload = if let Some(interrupt) = pending {
        let interrupt_id = interrupt
            .get("interrupt_id")
            .and_then(Value::as_str)
            .ok_or_else(|| anyhow::anyhow!("pending interrupt is missing interrupt_id"))?;
        let decision = resolve_interrupt_decision(interrupt, args)?;
        let decision_payload = args
            .note
            .as_ref()
            .map(|note| json!({ "answer": note, "note": note }));
        let res = client
            .resolve_interrupt(
                &run_id,
                interrupt_id,
                decision,
                decision_payload,
                Some("operator"),
            )
            .await;
        client.close().await;
        res?
    } else {
        let res = stream_rpc_run(
            &mut client,
            "run.resume",
            json!({ "run_id": run_id }),
            opts,
            crate::inline::RunContext::default(),
            None,
            None,
        )
        .await;
        client.close().await;
        res?
    };
    emit_rpc_result("Resume", &payload, mode)?;
    Ok(exit_code_for_payload(&payload))
}

async fn execute_rpc_pause(args: &PauseArgs, opts: &GlobalOpts) -> Result<i32> {
    let mode = opts.output_mode();
    let mut client = DaemonRpcClient::connect_or_spawn(opts).await?;
    let run_id = match args.run_id.clone() {
        Some(id) => id,
        None => match client.latest_run_id().await? {
            Some(id) => id,
            None => {
                client.close().await;
                eprintln!("error: no active run to pause; pass an explicit run id");
                return Ok(2);
            }
        },
    };
    let res = client.pause_run(Some(&run_id)).await;
    client.close().await;
    let payload = res?;
    emit_rpc_result("Pause", &payload, mode)?;
    Ok(exit_code_for_payload(&payload))
}

async fn execute_rpc_state(args: &StateArgs, opts: &GlobalOpts) -> Result<i32> {
    let mode = opts.output_mode();
    let mut client = DaemonRpcClient::connect_or_spawn(opts).await?;
    let res = match args.run_id.as_deref() {
        Some(run_id) => client.get_run_projection(run_id).await,
        None => client.list_runs(None, args.limit.max(1)).await,
    };
    client.close().await;
    let payload = res?;
    emit_rpc_result("State", &payload, mode)?;
    Ok(0)
}

async fn execute_rpc_skill(action: &Option<SkillAction>, opts: &GlobalOpts) -> Result<i32> {
    let mode = opts.output_mode();
    let resolved = action.clone().unwrap_or(SkillAction::List {
        status: "all".to_string(),
        min_confidence: 0.0,
    });
    let mut client = DaemonRpcClient::connect_or_spawn(opts).await?;
    let res = match resolved {
        SkillAction::List {
            status,
            min_confidence,
        } => {
            let raw_res = if status.eq_ignore_ascii_case("rejected") {
                client.list_rejected_skills(100).await
            } else {
                let state_filter = if status.eq_ignore_ascii_case("all") || status.trim().is_empty()
                {
                    None
                } else {
                    Some(status.as_str())
                };
                client.list_skills(state_filter, 100).await
            };
            raw_res.map(|mut val| {
                if min_confidence > 0.0 {
                    if let Some(arr) = val.get_mut("skills").and_then(Value::as_array_mut) {
                        arr.retain(|item| {
                            item.get("confidence")
                                .and_then(Value::as_f64)
                                .unwrap_or(1.0)
                                >= min_confidence
                        });
                    }
                }
                val
            })
        }
        SkillAction::Inspect { skill_id } => client.show_skill(&skill_id).await,
        SkillAction::Promote { skill_id, to } => {
            client.promote_skill(&skill_id, to.as_deref()).await
        }
        SkillAction::Retire { skill_id, reason } => {
            client.retire_skill(&skill_id, reason.as_deref()).await
        }
        SkillAction::Graph => client.get_skill_graph(None).await,
    };
    client.close().await;
    let payload = res?;
    emit_rpc_result("Skill", &payload, mode)?;
    Ok(0)
}

async fn execute_rpc_account(args: &AccountArgs, opts: &GlobalOpts) -> Result<i32> {
    let mode = opts.output_mode();
    let mut client = DaemonRpcClient::connect_or_spawn(opts).await?;
    let mut params = json!({
        "action": "health",
        "probe": !args.offline,
    });
    if let Some(ref provider) = args.provider {
        params["provider"] = json!(provider);
    }
    let res = client.call("account.dispatch", params).await;
    client.close().await;
    let payload = res?;
    match mode {
        OutputMode::Json => {
            println!("{}", serde_json::to_string_pretty(&payload)?);
        }
        OutputMode::Sarif => {
            anyhow::bail!(
                "--sarif is not supported for 'account'; it reports credential \
                     state, not diagnostics. Use --json for machine-readable output."
            );
        }
        OutputMode::Quiet => {
            let ok = payload.get("ok").and_then(Value::as_bool).unwrap_or(false);
            println!("{}", if ok { "ok" } else { "issues" });
        }
        OutputMode::Human => {
            let probed = payload
                .get("probed")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let accounts = payload
                .get("accounts")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            if accounts.is_empty() {
                println!("No provider accounts configured.");
                return Ok(0);
            }
            println!(
                "Provider {} ({}):",
                if probed {
                    "credentials"
                } else {
                    "keys (offline)"
                },
                if probed {
                    "live probe"
                } else {
                    "presence only"
                }
            );
            for acct in &accounts {
                let provider = acct.get("provider").and_then(Value::as_str).unwrap_or("?");
                let status = acct
                    .get("status")
                    .and_then(Value::as_str)
                    .unwrap_or("unknown");
                let detail = acct.get("detail").and_then(Value::as_str).unwrap_or("");
                let latency = acct
                    .get("latency_ms")
                    .and_then(Value::as_u64)
                    .map(|ms| format!("{ms}ms"))
                    .unwrap_or_else(|| "-".to_string());
                let balance_obj = acct.get("balance");
                let balance_str = balance_obj
                    .and_then(|b| b.get("available"))
                    .and_then(Value::as_bool)
                    .and_then(|avail| {
                        if avail {
                            let total = balance_obj
                                .and_then(|b| b.get("total"))
                                .and_then(Value::as_f64);
                            let currency = balance_obj
                                .and_then(|b| b.get("currency"))
                                .and_then(Value::as_str)
                                .unwrap_or("USD");
                            total.map(|t| format!("${t:.2} {currency}"))
                        } else {
                            let reason = balance_obj
                                .and_then(|b| b.get("reason"))
                                .and_then(Value::as_str);
                            Some(
                                reason
                                    .map(|r| format!("unavailable ({r})"))
                                    .unwrap_or_else(|| "unavailable".to_string()),
                            )
                        }
                    })
                    .unwrap_or_default();
                let icon = match status {
                    "valid" => "+",
                    "invalid" => "x",
                    "absent" => "-",
                    _ => "?",
                };
                let mut parts = vec![format!("  {icon} {provider:<12} {status}")];
                if !balance_str.is_empty() {
                    parts.push(balance_str);
                }
                parts.push(latency);
                if !detail.is_empty() {
                    parts.push(detail.to_string());
                }
                println!("{}", parts.join("  "));
            }
        }
    }
    Ok(0)
}

/// Hand off to the Python MCP server, which connects to the one daemon.
///
/// The server is a frontend process, not a second engine: it routes every
/// tool call through the running daemon's RPC surface. Nothing is printed
/// to stdout here, because on the stdio transport stdout is the protocol
/// stream and a stray line would corrupt it.
async fn execute_mcp_serve(args: &McpArgs, opts: &GlobalOpts) -> Result<i32> {
    if !matches!(args.transport.as_str(), "stdio" | "http") {
        anyhow::bail!(
            "unknown MCP transport {:?}; expected 'stdio' or 'http'",
            args.transport
        );
    }
    let repo_root = fs::canonicalize(&opts.repo).unwrap_or_else(|_| opts.repo.clone());
    ensure_daemon_running(opts, false).await?;
    let python = resolve_python_executable(&repo_root);
    let mut cmd = Command::new(&python);
    cmd.args(["-m", "codeguardian.cli.mcp_serve"]);
    cmd.args(["--repo", &repo_root.display().to_string()]);
    cmd.args([
        "--lockfile",
        &opts.resolved_lockfile().display().to_string(),
    ]);
    cmd.args(["--transport", &args.transport]);
    if args.allow_mutating {
        cmd.arg("--allow-mutating");
    }
    if args.check {
        cmd.arg("--check");
    }
    cmd.current_dir(&repo_root);
    let status = cmd
        .status()
        .context("failed to launch codeguardian.cli.mcp_serve")?;
    Ok(status.code().unwrap_or(0))
}

async fn execute_rpc_config(
    global_scope: bool,
    action: &Option<ConfigAction>,
    opts: &GlobalOpts,
) -> Result<i32> {
    let repo_root = fs::canonicalize(&opts.repo).unwrap_or_else(|_| opts.repo.clone());
    let mode = opts.output_mode();
    let resolved = action.clone().unwrap_or(ConfigAction::Show {
        reveal_secrets: false,
    });
    let params = match resolved {
        ConfigAction::Init { force } => json!({
            "action": "init",
            "repo": repo_root.display().to_string(),
            "global": global_scope,
            "force": force,
        }),
        ConfigAction::Show { reveal_secrets } => json!({
            "action": "show",
            "repo": repo_root.display().to_string(),
            "global": global_scope,
            "reveal_secrets": reveal_secrets,
        }),
        ConfigAction::Get { key } => json!({
            "action": "get",
            "repo": repo_root.display().to_string(),
            "global": global_scope,
            "key": key,
        }),
        ConfigAction::Set { key, value } => json!({
            "action": "set",
            "repo": repo_root.display().to_string(),
            "global": global_scope,
            "key": key,
            "value": value,
        }),
        ConfigAction::SetKey { provider, key } => {
            let api_key = match key {
                Some(value) => value,
                None => {
                    eprint!("Enter API key for {provider}: ");
                    let mut line = String::new();
                    std::io::stdin()
                        .read_line(&mut line)
                        .context("failed to read API key from stdin")?;
                    line.trim().to_string()
                }
            };
            if api_key.is_empty() {
                anyhow::bail!("API key must not be empty");
            }
            json!({
                "action": "set-key",
                "repo": repo_root.display().to_string(),
                "global": global_scope,
                "provider": provider,
                "api_key": api_key,
            })
        }
        ConfigAction::Doctor { offline } => json!({
            "action": "doctor",
            "repo": repo_root.display().to_string(),
            "global": global_scope,
            "offline": offline,
        }),
    };
    let mut client = DaemonRpcClient::connect_or_spawn(opts).await?;
    let res = client.call("config.dispatch", params).await;
    client.close().await;
    let payload = res?;
    emit_rpc_result("Config", &payload, mode)?;
    Ok(0)
}

#[allow(clippy::too_many_arguments)]
async fn stream_rpc_run(
    client: &mut DaemonRpcClient,
    method: &str,
    params: Value,
    opts: &GlobalOpts,
    context: crate::inline::RunContext,
    ui_rx: Option<tokio::sync::mpsc::UnboundedReceiver<crate::inline::UiControl>>,
    ui_tx: Option<tokio::sync::mpsc::UnboundedSender<crate::inline::UiControl>>,
) -> Result<Value> {
    let mode = opts.output_mode();
    if mode != OutputMode::Human {
        // Machine-readable modes observe the same terminal state as Human
        // mode. Only `--detach` returns the start acknowledgement early, so
        // CI can tell "accepted" apart from "finished" and read a real exit
        // code. The receiver is dropped at once: nothing is rendered, stdout
        // stays pure JSON, and the watch loop still runs to terminal because
        // `start_run` ignores event-send failures.
        let (tx, rx) = mpsc::unbounded_channel::<RpcStreamEvent>();
        drop(rx);
        return match method {
            "run.start" => client.start_run(params, Some(&tx)).await,
            "run.resume" => client.resume_run(params, Some(&tx)).await,
            _ => client.call_streaming(method, params, Some(&tx)).await,
        };
    }
    let no_live = opts.no_live;
    let animate = !opts.no_animations;
    let (tx, mut rx) = mpsc::unbounded_channel::<RpcStreamEvent>();
    let printer = tokio::spawn(async move {
        let mut caps = Capabilities::detect();
        if no_live {
            caps.live = false;
        }
        let mut renderer = InlineRenderer::with_capabilities(caps, animate);
        renderer.set_context(context);
        if let Some(control_rx) = ui_rx {
            renderer.set_control_rx(control_rx);
        }
        let mut ticker = tokio::time::interval(Duration::from_millis(33));
        ticker.set_missed_tick_behavior(MissedTickBehavior::Skip);
        loop {
            tokio::select! {
                incoming = rx.recv() => match incoming {
                    Some(ev) => renderer.apply(&ev),
                    None => break,
                },
                _ = ticker.tick() => renderer.tick(),
            }
            let _ = renderer.render();
        }
        let _ = renderer.finish();
    });

    let res = match method {
        "run.start" => client.start_run(params, Some(&tx)).await,
        "run.resume" => client.resume_run(params, Some(&tx)).await,
        _ => client.call_streaming(method, params, Some(&tx)).await,
    };

    // Plug 2: once the run settles, fetch one bounded diff excerpt and push it
    // (plus its +/- statistics) into the live tree before the stream closes.
    if let Ok(ref payload) = res {
        if let Some(run_id) = payload.get("run_id").and_then(Value::as_str) {
            if let Some(ui_tx) = &ui_tx {
                if let Ok(excerpt_val) = client.diff_excerpt(run_id, 12).await {
                    if let Some(diff_str) = excerpt_val.get("diff").and_then(Value::as_str) {
                        let excerpt = crate::inline::diff::parse_excerpt(diff_str, 12);
                        let plan_extras = crate::inline::rows::RowExtras {
                            plan_files: excerpt.file.as_ref().map(|_| 1),
                            plan_added: Some(excerpt.added()),
                            plan_removed: Some(excerpt.removed()),
                            ..Default::default()
                        };
                        let _ = ui_tx.send(crate::inline::UiControl::Extras(plan_extras));
                        let _ = ui_tx.send(crate::inline::UiControl::Diff(excerpt));
                    }
                }
            }
        }
    }

    // Give the printer one tick to drain the control channel and paint the
    // diff card before the event stream closes and the task is joined.
    tokio::time::sleep(Duration::from_millis(60)).await;
    drop(tx);
    let _ = printer.await;
    res
}

/// SARIF tool driver name for a run-family command label.
fn sarif_driver_name(label: &str) -> String {
    format!("codeguardian-{}", label.to_ascii_lowercase())
}

/// Build a SARIF 2.1.0 document from a run-family RPC payload.
///
/// The envelope matches `cg verify --sarif` and `cg check --sarif` so one
/// consumer parses every CodeGuardian SARIF stream. A failed run contributes
/// one result carrying the engine's domain code, message, and suggested
/// action. A run with no error contributes an empty `results` array, which is
/// a truthful "nothing to report" for that run.
fn sarif_from_run_payload(label: &str, payload: &Value) -> Value {
    let projection = payload.get("projection").unwrap_or(payload);
    let mut results: Vec<Value> = Vec::new();
    if let Some(err) = projection.get("error").filter(|v| !v.is_null()) {
        let code = err
            .get("code")
            .and_then(Value::as_str)
            .or_else(|| err.get("error_code").and_then(Value::as_str))
            .unwrap_or("ERROR");
        let message = err
            .get("message")
            .and_then(Value::as_str)
            .unwrap_or("Execution failed");
        let mut result = json!({
            "ruleId": code,
            "level": "error",
            "message": { "text": message },
            "locations": [],
        });
        if let Some(action) = err
            .get("suggested_action")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|a| !a.is_empty())
        {
            result["help"] = json!({ "text": action });
        }
        if let Some(run_id) = projection.get("run_id").and_then(Value::as_str) {
            result["partialFingerprints"] = json!({ "runId": run_id });
        }
        results.push(result);
    }
    json!({
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {
                "driver": {
                    "name": sarif_driver_name(label),
                    "version": env!("CARGO_PKG_VERSION"),
                }
            },
            "results": results,
        }]
    })
}

/// Emit the machine/human payload for a completed RPC command.
///
/// In Human mode a streamed run (top-level `run_id` plus `projection`) has
/// already been drawn in full by the inline renderer on stderr, so stdout
/// carries only a copy-pasteable follow-up hint instead of duplicating the
/// status line. Non-streamed payloads keep their informative rendering.
fn emit_rpc_result(label: &str, payload: &Value, mode: OutputMode) -> Result<()> {
    match mode {
        OutputMode::Json => {
            println!("{}", serde_json::to_string_pretty(payload)?);
        }
        OutputMode::Sarif => {
            if matches!(label, "Run" | "Resume" | "Pause") {
                let sarif = sarif_from_run_payload(label, payload);
                println!("{}", serde_json::to_string_pretty(&sarif)?);
            } else {
                anyhow::bail!(
                    "--sarif is not supported for '{label}'; it reports state, not \
                     diagnostics. Use --json for machine-readable output."
                );
            }
        }
        OutputMode::Quiet => {
            if let Some(run_id) = payload.get("run_id").and_then(Value::as_str) {
                println!("{run_id}");
            } else if let Some(summary) = payload.get("summary").and_then(Value::as_str) {
                println!("{summary}");
            } else {
                println!("{}", serde_json::to_string(payload)?);
            }
        }
        OutputMode::Human => {
            let run_id = payload.get("run_id").and_then(Value::as_str);
            let has_projection = payload.get("projection").is_some();
            match (run_id, has_projection) {
                (Some(rid), true) => println!("Next: cg state {rid}"),
                (Some(rid), false) => {
                    println!("{label} [run_id={rid}]:");
                    if let Some(summary) = payload.get("summary").and_then(Value::as_str) {
                        println!("{summary}");
                    }
                }
                (None, _) => {
                    if let Some(summary) = payload.get("summary").and_then(Value::as_str) {
                        println!("{summary}");
                    } else {
                        println!("{}", serde_json::to_string_pretty(payload)?);
                    }
                }
            }
        }
    }
    Ok(())
}

fn resolve_rpc_target(
    explicit: Option<&str>,
    directive: Option<&str>,
    repo_root: &std::path::Path,
) -> String {
    if let Some(trimmed) = explicit.map(str::trim).filter(|s| !s.is_empty()) {
        // Normalize in-repo absolute targets to repo-relative form: the
        // daemon's symbol index is keyed by repository-relative paths, and
        // `file:symbol` suffixes must survive the rewrite untouched.
        let (file_part, sym) = match trimmed.rsplit_once(':') {
            Some((f, s))
                if !f.is_empty() && !s.is_empty() && std::path::Path::new(f).is_absolute() =>
            {
                (f, Some(s))
            }
            _ => (trimmed, None),
        };
        let path = std::path::Path::new(file_part);
        if path.is_absolute() {
            if let Ok(rel) = path.strip_prefix(repo_root) {
                let rel_str = rel.to_string_lossy().replace('\\', "/");
                return match sym {
                    Some(s) => format!("{rel_str}:{s}"),
                    None => rel_str,
                };
            }
        }
        return trimmed.to_string();
    }
    if let Some(text) = directive {
        for tok in text.split_whitespace().rev() {
            if tok.starts_with('-') {
                continue;
            }
            let norm = tok.trim_matches(|c: char| "\"'`.,:;()".contains(c));
            if norm.is_empty() {
                continue;
            }
            let file_part = norm.split_once(':').map(|(f, _)| f).unwrap_or(norm);
            let candidate = if std::path::Path::new(file_part).is_absolute() {
                std::path::PathBuf::from(file_part)
            } else {
                repo_root.join(file_part)
            };
            if candidate.exists() && candidate != repo_root {
                if let Ok(rel) = candidate.strip_prefix(repo_root) {
                    let rel_str = rel.to_string_lossy().replace('\\', "/");
                    if let Some((_, sym)) = norm.split_once(':') {
                        if !sym.is_empty() {
                            return format!("{rel_str}:{sym}");
                        }
                    }
                    return rel_str;
                }
                return norm.to_string();
            }
        }
    }
    ".".to_string()
}

fn resolve_rpc_directive(explicit: Option<&str>, target: &str, fix: bool) -> String {
    if let Some(trimmed) = explicit.map(str::trim).filter(|s| !s.is_empty()) {
        return trimmed.to_string();
    }
    if fix {
        format!("Audit and remediate verified issues in {target}")
    } else {
        format!("Audit and verify {target}")
    }
}

fn resolve_rpc_workflow_mode(raw: &str) -> &'static str {
    if raw.trim().eq_ignore_ascii_case("greenfield") {
        "greenfield"
    } else {
        "legacy"
    }
}

fn resolve_interrupt_decision(interrupt: &Value, args: &ResumeArgs) -> Result<&'static str> {
    let options: Vec<&str> = interrupt
        .get("options")
        .and_then(Value::as_array)
        .map(|opts| {
            opts.iter()
                .filter_map(|option| option.get("id").and_then(Value::as_str))
                .collect()
        })
        .unwrap_or_default();
    let pick = |candidates: &[&'static str]| {
        candidates
            .iter()
            .copied()
            .find(|candidate| options.contains(candidate))
    };
    if args.approve {
        return pick(&["approve", "apply"]).ok_or_else(|| {
            anyhow::anyhow!(
                "interrupt has no approve-style option; supply --note for a clarification"
            )
        });
    }
    if args.reject {
        return pick(&["reject", "decline", "abort"])
            .ok_or_else(|| anyhow::anyhow!("interrupt has no reject-style option"));
    }
    if args.note.is_some() {
        return pick(&["clarify"]).ok_or_else(|| {
            anyhow::anyhow!(
                "interrupt does not accept a clarification note; use --approve or --reject"
            )
        });
    }
    Err(anyhow::anyhow!(
        "run is waiting on an interrupt; pass --approve, --reject, or --note"
    ))
}

fn exit_code_for_domain_code(code: &str, category: Option<&str>) -> i32 {
    match code {
        "MODEL_CONTEXT_EXCEEDED" => 4,
        "APPLY_CONFLICT" | "ROLLBACK_FAILED" => 5,
        "SECRET_KEYCHAIN_ERROR" => 3,
        _ => {
            let resolved = match category.unwrap_or("system") {
                "system" => known_code_category(code).unwrap_or("system"),
                other => other,
            };
            match resolved {
                "user" => 2,
                "auth" => 3,
                "sandbox" | "plugin" => 5,
                "network" | "model" => 6,
                _ => 10,
            }
        }
    }
}

fn known_code_category(code: &str) -> Option<&'static str> {
    match code {
        "CONFIG_INVALID"
        | "REPO_NOT_FOUND"
        | "FILE_NOT_FOUND"
        | "PATTERN_INVALID"
        | "FILE_PERMISSION_DENIED" => Some("user"),
        "MODEL_AUTH_FAILED" | "REPO_AUTH_FAILED" | "APPLY_AUTH_FAILED" => Some("auth"),
        "MODEL_RATE_LIMITED" | "MODEL_UNAVAILABLE" | "PROVIDER_UNAVAILABLE" => Some("model"),
        "SANDBOX_CREATE_FAILED" => Some("sandbox"),
        _ => None,
    }
}

fn exit_code_for_error(err: &anyhow::Error) -> i32 {
    if let Some(rpc) = err.downcast_ref::<crate::rpc::RpcCallError>() {
        if let Some(code) = rpc.error_code() {
            return exit_code_for_domain_code(code, rpc.category());
        }
        return match rpc.code {
            -32700 | -32600 | -32601 | -32602 | -32002 => 2,
            -32003 => 3,
            _ => 10,
        };
    }
    1
}

fn exit_code_for_payload(payload: &Value) -> i32 {
    let projection = payload.get("projection").unwrap_or(payload);
    let status = projection
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or("");
    if matches!(status, "paused" | "cancelled" | "stopped" | "interrupted") {
        return 7;
    }
    if let Some(err) = projection.get("error").filter(|v| !v.is_null()) {
        let code = err
            .get("error_code")
            .or_else(|| err.get("code"))
            .and_then(Value::as_str);
        if let Some(code) = code {
            return exit_code_for_domain_code(code, err.get("category").and_then(Value::as_str));
        }
    }
    let ok = payload
        .get("passed")
        .or_else(|| payload.get("ok"))
        .and_then(Value::as_bool)
        .unwrap_or(matches!(status, "completed" | "running" | "idle" | ""));
    if ok {
        0
    } else {
        1
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn exit_mapper_accepts_live_ack_and_terminal_states() {
        assert_eq!(exit_code_for_payload(&json!({"status": "running"})), 0);
        assert_eq!(exit_code_for_payload(&json!({"status": "completed"})), 0);
        assert_eq!(exit_code_for_payload(&json!({"status": "paused"})), 7);
        assert_eq!(
            exit_code_for_payload(&json!({
                "status": "failed",
                "error": {"code": "MODEL_AUTH_FAILED", "category": "auth"}
            })),
            3
        );
    }

    #[test]
    fn exit_mapper_wire_codes_and_category_fallback() {
        let wire = crate::rpc::RpcCallError {
            code: -32602,
            message: "invalid params".into(),
            data: None,
        };
        assert_eq!(exit_code_for_error(&anyhow::Error::new(wire)), 2);
        let mislabeled = crate::rpc::RpcCallError {
            code: -32001,
            message: "not found".into(),
            data: Some(json!({"error_code": "FILE_NOT_FOUND", "category": "system"})),
        };
        assert_eq!(exit_code_for_error(&anyhow::Error::new(mislabeled)), 2);
    }

    #[test]
    fn sarif_envelope_matches_the_local_verify_shape() {
        let doc = sarif_from_run_payload("Run", &json!({"status": "completed"}));
        assert_eq!(doc["version"], "2.1.0");
        assert!(doc["$schema"]
            .as_str()
            .is_some_and(|s| s.contains("sarif-2.1.0")));
        assert_eq!(doc["runs"][0]["tool"]["driver"]["name"], "codeguardian-run");
        assert_eq!(doc["runs"][0]["results"].as_array().map(Vec::len), Some(0));
    }

    #[test]
    fn sarif_carries_the_domain_code_and_suggested_action() {
        let payload = json!({
            "run_id": "run-x",
            "projection": {
                "run_id": "run-x",
                "status": "failed",
                "error": {
                    "code": "FILE_NOT_FOUND",
                    "message": "target did not resolve to a declaration",
                    "suggested_action": "Verify the target file path exists."
                }
            }
        });
        let doc = sarif_from_run_payload("Run", &payload);
        let results = doc["runs"][0]["results"].as_array().expect("results array");
        assert_eq!(results.len(), 1);
        assert_eq!(results[0]["ruleId"], "FILE_NOT_FOUND");
        assert_eq!(results[0]["level"], "error");
        assert_eq!(
            results[0]["help"]["text"],
            "Verify the target file path exists."
        );
        assert_eq!(results[0]["partialFingerprints"]["runId"], "run-x");
    }

    #[test]
    fn sarif_accepts_the_wire_error_code_key() {
        let payload = json!({
            "status": "failed",
            "error": {"error_code": "MODEL_AUTH_FAILED", "message": "no key"}
        });
        let doc = sarif_from_run_payload("Resume", &payload);
        assert_eq!(doc["runs"][0]["results"][0]["ruleId"], "MODEL_AUTH_FAILED");
        assert_eq!(
            doc["runs"][0]["tool"]["driver"]["name"],
            "codeguardian-resume"
        );
    }
}
