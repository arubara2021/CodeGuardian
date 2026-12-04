//! Entrypoint for the `codeguardian-tui` Ratatui terminal control plane.
//!
//! Configures raw terminal mode, alternate screen buffer, mouse capture, a
//! panic-safe terminal restoration hook, the background WebSocket JSON-RPC
//! client task, and the deterministic 60fps (`16.67ms`) render loop.

mod app;
mod events;
mod rpc_client;
mod ui;

use std::io::{self, Stdout};
use std::path::PathBuf;
use std::time::{Duration, Instant};

use anyhow::{Context, Result};
use crossterm::event::{self, DisableMouseCapture, EnableMouseCapture};
use crossterm::execute;
use crossterm::terminal::{
    disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen,
};
use ratatui::backend::CrosstermBackend;
use ratatui::Terminal;
use tokio::time::{interval, MissedTickBehavior};

use crate::app::App;
use crate::events::{dispatch_ui_action, map_terminal_event};
use crate::rpc_client::{spawn_rpc_client, RpcConnectionConfig};
use crate::ui::animations::AnimationEngine;
use crate::ui::theme::Theme;

const FRAME_BUDGET: Duration = Duration::from_micros(16_667);

/// Parsed CLI options accepted by the `codeguardian-tui` binary.
#[derive(Debug, Clone)]
struct CliOptions {
    lockfile_path: PathBuf,
    ws_url: Option<String>,
    token: Option<String>,
    run_id: Option<String>,
    no_animations: bool,
    host: Option<String>,
    port: Option<u16>,
}

impl CliOptions {
    fn from_env_and_args() -> Self {
        let mut lockfile_path = RpcConnectionConfig::default_lockfile_path();
        let mut ws_url = None;
        let mut token = None;
        let mut run_id = None;
        let mut host = None;
        let mut port = None;
        let mut no_animations = std::env::var("CI")
            .map(|v| v.eq_ignore_ascii_case("true") || v == "1")
            .unwrap_or(false)
            || std::env::var("NO_COLOR").is_ok();

        let mut args = std::env::args().skip(1);
        while let Some(arg) = args.next() {
            match arg.as_str() {
                "--lockfile" => {
                    if let Some(val) = args.next() {
                        lockfile_path = PathBuf::from(val);
                    }
                }
                "--ws-url" => {
                    ws_url = args.next();
                }
                "--token" => {
                    token = args.next();
                }
                "--run-id" => {
                    run_id = args.next();
                }
                "--host" => {
                    host = args.next();
                }
                "--port" => {
                    port = args.next().and_then(|v| v.parse::<u16>().ok());
                }
                // Recognized for CLI parity; the value is consumed so it is
                // never misparsed. Form pre-fill lands with the TUI upgrade.
                "--repo" => {
                    let _ = args.next();
                }
                "--no-animations" => {
                    no_animations = true;
                }
                _ => {}
            }
        }

        Self {
            lockfile_path,
            ws_url,
            token,
            run_id,
            no_animations,
            host,
            port,
        }
    }
}

/// RAII guard ensuring raw mode and alternate screen are always restored on exit or panic.
struct TerminalGuard {
    terminal: Terminal<CrosstermBackend<Stdout>>,
}

impl TerminalGuard {
    fn enter() -> Result<Self> {
        enable_raw_mode().context("failed to enable terminal raw mode")?;
        let mut stdout = io::stdout();
        execute!(stdout, EnterAlternateScreen, EnableMouseCapture)
            .context("failed to enter alternate screen")?;
        let backend = CrosstermBackend::new(stdout);
        let mut terminal =
            Terminal::new(backend).context("failed to initialize Ratatui terminal")?;
        terminal
            .clear()
            .context("failed to clear terminal screen")?;
        Ok(Self { terminal })
    }
}

impl Drop for TerminalGuard {
    fn drop(&mut self) {
        let _ = disable_raw_mode();
        let _ = execute!(
            self.terminal.backend_mut(),
            LeaveAlternateScreen,
            DisableMouseCapture
        );
        let _ = self.terminal.show_cursor();
    }
}

fn install_panic_hook() {
    let default_hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |panic_info| {
        let _ = disable_raw_mode();
        let mut stdout = io::stdout();
        let _ = execute!(stdout, LeaveAlternateScreen, DisableMouseCapture);
        default_hook(panic_info);
    }));
}

#[tokio::main]
async fn main() -> Result<()> {
    let opts = CliOptions::from_env_and_args();
    install_panic_hook();

    let theme = Theme::load_with_overrides();
    let mut fx_engine = AnimationEngine::new(!opts.no_animations);

    // An explicit --host/--port (forwarded by `cg tui` only when the operator
    // set them) overrides lockfile discovery; the bearer token still resolves
    // from the lockfile via RpcConnectionConfig::resolve_endpoint.
    let ws_url_override = match (&opts.host, opts.port) {
        (Some(host), Some(port)) => Some(format!("ws://{host}:{port}/rpc")),
        _ => opts.ws_url,
    };
    let conn_cfg = RpcConnectionConfig {
        lockfile_path: opts.lockfile_path,
        ws_url_override,
        token_override: opts.token,
        initial_run_id: opts.run_id.clone(),
    };
    let (rpc_handle, mut rpc_rx) = spawn_rpc_client(conn_cfg);

    let mut app = App::new(opts.run_id, Some(rpc_handle));
    let mut guard = TerminalGuard::enter()?;

    let mut frame_ticker = interval(FRAME_BUDGET);
    frame_ticker.set_missed_tick_behavior(MissedTickBehavior::Skip);
    let mut last_frame = Instant::now();

    while !app.should_quit {
        frame_ticker.tick().await;
        let now = Instant::now();
        let elapsed = now.saturating_duration_since(last_frame);
        last_frame = now;

        while let Ok(rpc_event) = rpc_rx.try_recv() {
            app.apply_rpc_event(rpc_event);
        }

        while event::poll(Duration::ZERO).unwrap_or(false) {
            if let Ok(term_event) = event::read() {
                let action = map_terminal_event(&app, term_event);
                dispatch_ui_action(&mut app, action);
            }
        }

        app.on_tick();
        for trigger in app.drain_animations() {
            fx_engine.enqueue(trigger, &theme);
        }

        guard.terminal.draw(|frame| {
            ui::render(frame, &mut app, &theme, &mut fx_engine, elapsed);
        })?;
    }

    Ok(())
}
