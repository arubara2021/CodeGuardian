//! Single source of truth `clap` CLI schema shared by OS invocation and Spatial HUD slash commands.

use std::env;
use std::path::PathBuf;

use clap::{Args, Parser, Subcommand, ValueEnum};
use serde::{Deserialize, Serialize};

/// Unified default daemon bind/connect host.
pub const DEFAULT_DAEMON_HOST: &str = "127.0.0.1";

/// Unified default daemon WebSocket JSON-RPC port.
pub const DEFAULT_DAEMON_PORT: u16 = 48910;

/// Default number of visible stage cards in the bounded sliding viewport.
pub const DEFAULT_WINDOW_SIZE: usize = 5;

/// Supported CLI output serialization modes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum OutputMode {
    Human,
    Json,
    Sarif,
    Quiet,
}

/// Risk band override choices accepted on the command line.
#[derive(Debug, Clone, Copy, PartialEq, Eq, ValueEnum, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RiskBandArg {
    Proceed,
    Review,
    Block,
}

impl RiskBandArg {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Proceed => "proceed",
            Self::Review => "review",
            Self::Block => "block",
        }
    }
}

/// Top-level `cg` / `codeguardian` command-line interface.
#[derive(Debug, Clone, Parser)]
#[command(
    name = "codeguardian",
    bin_name = "cg",
    version,
    about = "Local agentic code analysis and remediation control plane.",
    disable_help_subcommand = true
)]
pub struct Cli {
    #[command(flatten)]
    pub global: GlobalOpts,

    /// Subcommand to execute. Omit on an interactive TTY to launch the full-screen Spatial HUD.
    #[command(subcommand)]
    pub command: Option<Commands>,
}

/// Global flags available across all subcommands and Spatial HUD invocations.
#[derive(Debug, Clone, Args)]
pub struct GlobalOpts {
    /// Workspace repository root path (defaults to current directory).
    #[arg(long, global = true, default_value = ".")]
    pub repo: PathBuf,

    /// Daemon bind/connect host address.
    #[arg(long, global = true, env = "CODEGUARDIAN_HOST", default_value = DEFAULT_DAEMON_HOST)]
    pub host: String,

    /// Daemon TCP port.
    #[arg(long, global = true, env = "CODEGUARDIAN_PORT", default_value_t = DEFAULT_DAEMON_PORT)]
    pub port: u16,

    /// Path to daemon discovery lockfile (defaults to ~/.codeguardian/daemon.json).
    #[arg(long, global = true, env = "CODEGUARDIAN_LOCKFILE")]
    pub lockfile: Option<PathBuf>,

    /// Path to SQLite state database (defaults to ~/.codeguardian/codeguardian.db).
    #[arg(long, global = true, env = "CODEGUARDIAN_DB_PATH")]
    pub db_path: Option<PathBuf>,

    /// Maximum visible stage cards in the sliding viewport.
    #[arg(long, global = true, default_value_t = DEFAULT_WINDOW_SIZE)]
    pub window_size: usize,

    /// Run in-process without starting or connecting to the background daemon.
    #[arg(long, global = true, default_value_t = false)]
    pub no_daemon: bool,

    /// Disable terminal animations and live spinners.
    #[arg(long, global = true, default_value_t = false)]
    pub no_animations: bool,
    /// Disable in-place live rendering and append plain lines instead.
    #[arg(long, global = true, default_value_t = false)]
    pub no_live: bool,

    /// Emit machine-readable JSON output.
    #[arg(
        long,
        global = true,
        default_value_t = false,
        conflicts_with_all = ["sarif", "quiet"]
    )]
    pub json: bool,

    /// Emit SARIF 2.1.0 diagnostic output.
    #[arg(
        long,
        global = true,
        default_value_t = false,
        conflicts_with_all = ["json", "quiet"]
    )]
    pub sarif: bool,

    /// Emit minimal output.
    #[arg(
        short = 'q',
        long,
        global = true,
        default_value_t = false,
        conflicts_with_all = ["json", "sarif"]
    )]
    pub quiet: bool,
}

impl GlobalOpts {
    /// Resolve the active output serialization mode from `--json`, `--sarif`, or `--quiet`.
    pub fn output_mode(&self) -> OutputMode {
        if self.sarif {
            OutputMode::Sarif
        } else if self.json {
            OutputMode::Json
        } else if self.quiet {
            OutputMode::Quiet
        } else {
            OutputMode::Human
        }
    }

    /// Resolve `~/.codeguardian` home directory.
    pub fn codeguardian_home() -> PathBuf {
        if let Ok(custom) = env::var("CODEGUARDIAN_HOME") {
            let trimmed = custom.trim();
            if !trimmed.is_empty() {
                return PathBuf::from(trimmed);
            }
        }
        env::var("HOME")
            .or_else(|_| env::var("USERPROFILE"))
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from("."))
            .join(".codeguardian")
    }

    /// Resolve the daemon discovery lockfile path.
    pub fn resolved_lockfile(&self) -> PathBuf {
        self.lockfile
            .clone()
            .unwrap_or_else(|| Self::codeguardian_home().join("daemon.json"))
    }

    /// Resolve the SQLite state database path.
    pub fn resolved_db_path(&self) -> PathBuf {
        self.db_path
            .clone()
            .unwrap_or_else(|| Self::codeguardian_home().join("codeguardian.db"))
    }

    /// Format the WebSocket JSON-RPC endpoint URL (`ws://host:port`).
    pub fn daemon_ws_url(&self) -> String {
        format!("ws://{}:{}", self.host, self.port)
    }
}

/// All supported CLI and Spatial HUD subcommands.
#[derive(Debug, Clone, Subcommand)]
pub enum Commands {
    /// Launch the interactive Ratatui terminal control plane.
    #[command(visible_alias = "ui")]
    Tui(TuiArgs),

    /// Manage the local single-writer WebSocket JSON-RPC daemon.
    Daemon(DaemonArgs),

    /// Show unified daemon health, latest run status, and workspace summary.
    #[command(visible_alias = "st")]
    Status(StatusArgs),

    /// Run a read-only 4-stage audit (recon, blast, verify, and 1 reviewer agent).
    Check(CheckArgs),

    /// Map repository AST symbols, imports, and structural hotspots.
    Recon(ReconArgs),

    /// Analyze downstream dependency blast radius and risk band.
    Blast(BlastArgs),

    /// Run deterministic syntax, lint, and test gates on workspace changes.
    Verify(VerifyArgs),

    /// Start and monitor a CodeGuardian analysis or remediation run.
    #[command(visible_alias = "r")]
    Run(RunArgs),
    /// Run the full remediation swarm with verified patch apply.
    #[command(visible_alias = "sw")]
    Swarm(RunArgs),

    /// Resume a paused run or resolve a pending human-in-the-loop interrupt.
    Resume(ResumeArgs),

    /// Pause an active run at the next phase boundary.
    Pause(PauseArgs),

    /// Inspect run projections or list recorded runs.
    State(StateArgs),

    /// Verify cryptographic SHA-256 audit log integrity.
    Audit(AuditArgs),

    /// Initialize, inspect, update, and diagnose CodeGuardian configuration.
    Config(ConfigArgs),

    /// Inspect, promote, retire, and graph procedural skills.
    Skill(SkillArgs),
    /// Show provider credential validity, balance, and quota information.
    #[command(visible_alias = "credits")]
    Account(AccountArgs),
    /// Serve CodeGuardian's curated tool set to an external MCP host.
    Mcp(McpArgs),
}

#[derive(Debug, Clone, Args, Default)]
pub struct TuiArgs {
    /// Attach directly to a specific run identifier.
    #[arg(long)]
    pub run_id: Option<String>,

    /// Explicit path to the `codeguardian-tui` binary.
    #[arg(long)]
    pub tui_bin: Option<PathBuf>,

    /// Do not auto-start the background daemon when launching TUI.
    #[arg(long, default_value_t = false)]
    pub no_auto_start: bool,

    /// Build the TUI binary with `cargo build` if not already compiled.
    #[arg(long, default_value_t = false)]
    pub build: bool,
}

#[derive(Debug, Clone, Args)]
pub struct DaemonArgs {
    #[command(subcommand)]
    pub action: DaemonAction,
}

#[derive(Debug, Clone, Subcommand)]
pub enum DaemonAction {
    /// Start the background WebSocket JSON-RPC daemon.
    Start {
        /// Run in foreground instead of detaching.
        #[arg(long, default_value_t = false)]
        foreground: bool,
    },
    /// Stop the running background daemon.
    Stop,
    /// Restart the background daemon.
    Restart,
    /// Show daemon process health and lockfile status.
    Status,
    /// Print recent daemon log entries.
    Logs {
        /// Number of trailing log lines to show.
        #[arg(short = 'n', long, default_value_t = 40)]
        lines: usize,
    },
}

#[derive(Debug, Clone, Args, Default)]
pub struct StatusArgs {
    /// Specific run identifier to inspect.
    pub run_id: Option<String>,
}

#[derive(Debug, Clone, Args, Default)]
pub struct CheckArgs {
    /// Optional file path, directory, or symbol target.
    pub target: Option<String>,
    /// Target supplied as `--target` (folded into `target` after parsing).
    #[arg(long = "target", conflicts_with = "target")]
    pub target_flag: Option<String>,

    /// Restrict check scope to uncommitted git changes.
    #[arg(long, default_value_t = false)]
    pub changed: bool,

    /// Skip deep reviewer passes for fast local feedback.
    #[arg(long, default_value_t = false)]
    pub fast: bool,

    /// Skip test suite execution during verification gate.
    #[arg(long, default_value_t = false)]
    pub skip_tests: bool,

    /// Natural-language audit focus directive.
    #[arg(long)]
    pub directive: Option<String>,

    /// Attempt automated remediation after audit findings.
    #[arg(long, default_value_t = false)]
    pub fix: bool,
}

#[derive(Debug, Clone, Args, Default)]
pub struct ReconArgs {
    /// Optional file path, directory, or symbol filter.
    pub target: Option<String>,
    /// Filter supplied as `--target` (folded into `target` after parsing).
    #[arg(long = "target", conflicts_with = "target")]
    pub target_flag: Option<String>,

    /// Maximum number of top hotspots/symbols to display.
    #[arg(long, default_value_t = 25)]
    pub limit: usize,
}

#[derive(Debug, Clone, Args, Default)]
pub struct BlastArgs {
    /// Target file path or symbol name.
    pub target: Option<String>,
    /// Target supplied as `--target` (folded into `target` after parsing).
    #[arg(long = "target", conflicts_with = "target")]
    pub target_flag: Option<String>,

    /// Compute blast radius across all modified git files.
    #[arg(long, default_value_t = false)]
    pub changed: bool,

    /// Maximum transitive dependency traversal depth.
    #[arg(long, default_value_t = 4)]
    pub max_depth: usize,

    /// Override computed risk band (`proceed`, `review`, `block`).
    #[arg(long, value_enum)]
    pub band_override: Option<RiskBandArg>,
}

#[derive(Debug, Clone, Args, Default)]
pub struct VerifyArgs {
    /// Optional file path or directory target.
    pub target: Option<String>,
    /// Target supplied as `--target` (folded into `target` after parsing).
    #[arg(long = "target", conflicts_with = "target")]
    pub target_flag: Option<String>,

    /// Restrict verification gates to uncommitted git changes.
    #[arg(long, default_value_t = false)]
    pub changed: bool,

    /// Skip test runner execution (run syntax and lint gates only).
    #[arg(long, default_value_t = false)]
    pub skip_tests: bool,

    /// Per-gate command timeout in seconds.
    #[arg(long, default_value_t = 120)]
    pub timeout: u64,
}

#[derive(Debug, Clone, Args, Default)]
pub struct RunArgs {
    /// Natural-language task directive or problem statement.
    #[arg(num_args = 1.., value_name = "DIRECTIVE")]
    pub directive: Vec<String>,

    /// Explicit file path or symbol target.
    #[arg(long)]
    pub target: Option<String>,

    /// Override computed risk band (`proceed`, `review`, `block`).
    #[arg(long, value_enum)]
    pub band_override: Option<RiskBandArg>,

    /// Maximum LLM spend budget in USD for this run.
    #[arg(long)]
    pub budget_usd: Option<f64>,

    /// Execution workflow mode (`legacy` or `greenfield`).
    #[arg(long, default_value = "legacy")]
    pub mode: String,

    /// Enforce deterministic verification gates before completing.
    #[arg(long, default_value_t = true)]
    pub verify: bool,
    /// Skip deterministic verification gates for this run.
    #[arg(long = "no-verify", default_value_t = false)]
    pub no_verify: bool,

    /// Apply generated patches directly to workspace files.
    #[arg(long, default_value_t = false)]
    pub apply: bool,

    /// Start run asynchronously in the daemon and return immediately.
    #[arg(long, default_value_t = false)]
    pub detach: bool,

    /// Stop after repository reconnaissance without invoking agents.
    #[arg(long, default_value_t = false)]
    pub recon_only: bool,
    /// Skip the pre-flight cost estimate printed before a run.
    #[arg(long, default_value_t = false)]
    pub no_estimate: bool,
}

impl RunArgs {
    /// Join positional directive tokens into a single trimmed prompt string.
    pub fn directive_text(&self) -> String {
        self.directive.join(" ").trim().to_string()
    }
}

#[derive(Debug, Clone, Args, Default)]
pub struct ResumeArgs {
    /// Run identifier to resume (defaults to latest paused/interrupted run).
    pub run_id: Option<String>,

    /// Approve a pending human-in-the-loop gate.
    #[arg(long, default_value_t = false, conflicts_with = "reject")]
    pub approve: bool,

    /// Reject a pending human-in-the-loop gate.
    #[arg(long, default_value_t = false, conflicts_with = "approve")]
    pub reject: bool,

    /// Optional operator note attached to the resume decision.
    #[arg(long)]
    pub note: Option<String>,
}

#[derive(Debug, Clone, Args, Default)]
pub struct PauseArgs {
    /// Active run identifier to pause (defaults to latest active run).
    pub run_id: Option<String>,
}

#[derive(Debug, Clone, Args, Default)]
pub struct StateArgs {
    /// Specific run identifier to inspect (omit to list recent runs).
    pub run_id: Option<String>,

    /// Maximum number of recorded runs to list.
    #[arg(long, default_value_t = 10)]
    pub limit: usize,
}

#[derive(Debug, Clone, Args, Default)]
pub struct AuditArgs {
    /// Run identifier whose SHA-256 audit chain should be verified.
    pub run_id: Option<String>,
}

#[derive(Debug, Clone, Args)]
pub struct ConfigArgs {
    /// Apply operation to user-global config (~/.codeguardian/config.toml).
    #[arg(long, global = true, default_value_t = false)]
    pub global: bool,

    #[command(subcommand)]
    pub action: Option<ConfigAction>,
}

#[derive(Debug, Clone, Subcommand)]
pub enum ConfigAction {
    /// Initialize a default CodeGuardian configuration file.
    Init {
        /// Overwrite existing configuration file.
        #[arg(long, default_value_t = false)]
        force: bool,
    },
    /// Display resolved configuration values.
    Show {
        /// Reveal masked API keys and secret tokens.
        #[arg(long, default_value_t = false)]
        reveal_secrets: bool,
    },
    /// Read a single configuration key.
    Get {
        /// Dotted configuration key path.
        key: String,
    },
    /// Update a single configuration key.
    Set {
        /// Dotted configuration key path.
        key: String,
        /// New configuration value.
        value: String,
    },
    /// Store a provider API key in the OS keychain.
    SetKey {
        /// Provider name (groq, anthropic, openai, deepseek).
        provider: String,
        /// API key value. When omitted, read one line from stdin.
        #[arg(long)]
        key: Option<String>,
    },
    /// Diagnose environment, API credentials, and daemon connectivity.
    Doctor {
        /// Skip live network credential probes; report presence only.
        #[arg(long, default_value_t = false)]
        offline: bool,
    },
}

#[derive(Debug, Clone, Args, Default)]
pub struct McpArgs {
    /// Transport to serve on: stdio for a local host, http for remote.
    #[arg(long, default_value = "stdio")]
    pub transport: String,
    /// Expose state-changing tools. Off by default; an MCP host is a model.
    #[arg(long, default_value_t = false)]
    pub allow_mutating: bool,
    /// Verify the daemon round trip and tool surface, then exit.
    #[arg(long, default_value_t = false)]
    pub check: bool,
}

#[derive(Debug, Clone, Args, Default)]
pub struct AccountArgs {
    /// Probe only this provider (groq, anthropic, openai, deepseek).
    #[arg(long)]
    pub provider: Option<String>,
    /// Skip live network probes; report credential presence only.
    #[arg(long, default_value_t = false)]
    pub offline: bool,
}

#[derive(Debug, Clone, Args)]
pub struct SkillArgs {
    #[command(subcommand)]
    pub action: Option<SkillAction>,
}

#[derive(Debug, Clone, Subcommand)]
pub enum SkillAction {
    /// List procedural skills stored in memory.
    List {
        /// Filter by lifecycle state (`all`, `draft`, `trial`, `active`, `stable`, `retired`, `rejected`).
        #[arg(long, default_value = "all")]
        status: String,

        /// Minimum confidence score threshold [0.0..1.0].
        #[arg(long, default_value_t = 0.0)]
        min_confidence: f64,
    },
    /// Inspect full details and provenance of a procedural skill.
    Inspect {
        /// Skill name.
        skill_id: String,
    },
    /// Advance a skill along the governed lifecycle (draft, trial, active, stable).
    Promote {
        /// Skill name.
        skill_id: String,
        /// Target lifecycle state. Defaults to the next legal transition server-side.
        #[arg(long = "to")]
        to: Option<String>,
    },
    /// Retire an outdated or superseded procedural skill.
    Retire {
        /// Skill name.
        skill_id: String,
        /// Optional audit note recorded with the retirement.
        #[arg(long)]
        reason: Option<String>,
    },
    /// Display the procedural skill dependency/provenance graph.
    Graph,
}

fn fold_target(target: &mut Option<String>, flag: &mut Option<String>) {
    if target.is_none() {
        *target = flag.take();
    }
}

impl Commands {
    /// Fold the `--target` flag into the positional target for local commands.
    pub fn normalize_targets(&mut self) {
        match self {
            Commands::Recon(a) => fold_target(&mut a.target, &mut a.target_flag),
            Commands::Blast(a) => fold_target(&mut a.target, &mut a.target_flag),
            Commands::Verify(a) => fold_target(&mut a.target, &mut a.target_flag),
            Commands::Check(a) => fold_target(&mut a.target, &mut a.target_flag),
            _ => {}
        }
    }
}

/// Parse a Spatial HUD slash command (e.g. `"/check src/main.rs --fix"`) through the shared `Cli` parser.
impl Commands {
    /// Fold `swarm` into `run` with swarm posture and apply enabled, so both
    /// the OS entrypoint and HUD slash parsing share one execution path.
    pub fn normalize_swarm(self) -> Self {
        match self {
            Commands::Swarm(mut args) => {
                args.mode = "swarm".to_string();
                args.apply = true;
                Commands::Run(args)
            }
            other => other,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_default_global_opts_with_unified_port() {
        let cli = Cli::try_parse_from(["cg"]).expect("bare invocation parses");
        assert_eq!(cli.global.host, "127.0.0.1");
        assert_eq!(cli.global.port, 48910);
        assert_eq!(cli.global.window_size, 5);
        assert!(cli.command.is_none());
    }

    #[test]
    fn run_directive_stops_at_flags() {
        let cli = Cli::try_parse_from(["cg", "run", "fix", "the", "bug", "--json", "--no-daemon"])
            .expect("flags after directive parse");
        assert!(cli.global.json);
        assert!(cli.global.no_daemon);
        match cli.command {
            Some(Commands::Run(args)) => assert_eq!(args.directive_text(), "fix the bug"),
            other => panic!("unexpected command: {other:?}"),
        }
    }

    #[test]
    fn target_flag_and_positional_are_equivalent() {
        let mut flag = Cli::try_parse_from(["cg", "verify", "--target", "src/lib.rs"])
            .expect("--target parses");
        if let Some(cmd) = &mut flag.command {
            cmd.normalize_targets();
        }
        let pos = Cli::try_parse_from(["cg", "verify", "src/lib.rs"]).expect("positional parses");
        match (flag.command, pos.command) {
            (Some(Commands::Verify(f)), Some(Commands::Verify(p))) => {
                assert_eq!(f.target.as_deref(), Some("src/lib.rs"));
                assert_eq!(f.target, p.target);
            }
            other => panic!("unexpected commands: {other:?}"),
        }
    }
}
