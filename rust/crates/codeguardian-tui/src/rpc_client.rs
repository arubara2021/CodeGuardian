//! Async WebSocket JSON-RPC 2.0 client for the CodeGuardian local daemon.
//!
//! Manages bearer-authenticated WebSocket transport, non-blocking command and
//! event channels to the UI loop, automatic reconnection with exponential
//! backoff, and lossless cursor-based `(last_seq, since_event_id)` replay.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use thiserror::Error;
use tokio::sync::mpsc;
use tokio::time::{interval, sleep};
use tokio_tungstenite::connect_async;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::HeaderValue;
use tokio_tungstenite::tungstenite::Message;

const JSONRPC_VERSION: &str = "2.0";
const MAX_RECONNECT_BACKOFF_MS: u64 = 5_000;
const INITIAL_RECONNECT_BACKOFF_MS: u64 = 250;

static IDEMPOTENCY_COUNTER: AtomicU64 = AtomicU64::new(1);

/// Errors produced by daemon discovery, WebSocket handshake, or RPC framing.
#[derive(Debug, Error)]
// Reserved error taxonomy. `HttpHeader` belongs to the typed handshake
// failure path; keeping the variant preserves the wire error surface.
#[allow(dead_code)]
pub enum RpcClientError {
    #[error("daemon lockfile not found at {0}")]
    LockfileMissing(PathBuf),

    #[error("failed to read daemon lockfile: {0}")]
    LockfileIo(#[from] std::io::Error),

    #[error("invalid JSON payload: {0}")]
    Json(#[from] serde_json::Error),

    #[error("invalid WebSocket request or header: {0}")]
    HttpHeader(String),

    #[error("WebSocket transport failure: {0}")]
    WebSocket(#[from] Box<tokio_tungstenite::tungstenite::Error>),
}

/// Discovery metadata persisted by the Python daemon in `daemon.json`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DaemonLockInfo {
    pub pid: u32,
    pub port: u16,
    pub ws_url: String,
    pub token: String,
    #[serde(default)]
    pub started_at: String,
    #[serde(default)]
    pub version: String,
}

/// Connection configuration resolved from CLI arguments and `daemon.json`.
#[derive(Debug, Clone)]
pub struct RpcConnectionConfig {
    pub lockfile_path: PathBuf,
    pub ws_url_override: Option<String>,
    pub token_override: Option<String>,
    pub initial_run_id: Option<String>,
}

impl RpcConnectionConfig {
    /// Resolve the default `~/.codeguardian/daemon.json` path honoring `CODEGUARDIAN_HOME`.
    pub fn default_lockfile_path() -> PathBuf {
        if let Ok(custom_home) = std::env::var("CODEGUARDIAN_HOME") {
            let trimmed = custom_home.trim();
            if !trimmed.is_empty() {
                return PathBuf::from(trimmed).join("daemon.json");
            }
        }
        if let Ok(home) = std::env::var("HOME") {
            return PathBuf::from(home)
                .join(".codeguardian")
                .join("daemon.json");
        }
        if let Ok(user_profile) = std::env::var("USERPROFILE") {
            return PathBuf::from(user_profile)
                .join(".codeguardian")
                .join("daemon.json");
        }
        PathBuf::from(".codeguardian").join("daemon.json")
    }

    /// Resolve active WebSocket URL and bearer token from overrides or the lockfile.
    pub fn resolve_endpoint(&self) -> Result<(String, String), RpcClientError> {
        if let (Some(url), Some(token)) = (&self.ws_url_override, &self.token_override) {
            return Ok((url.clone(), token.clone()));
        }

        let lock = read_daemon_lockfile(&self.lockfile_path)?;
        let ws_url = self
            .ws_url_override
            .clone()
            .unwrap_or_else(|| lock.ws_url.clone());
        let token = self
            .token_override
            .clone()
            .unwrap_or_else(|| lock.token.clone());
        Ok((ws_url, token))
    }
}

/// Read and parse `daemon.json` from disk.
pub fn read_daemon_lockfile(path: &Path) -> Result<DaemonLockInfo, RpcClientError> {
    if !path.is_file() {
        return Err(RpcClientError::LockfileMissing(path.to_path_buf()));
    }
    let raw = std::fs::read_to_string(path)?;
    let parsed: DaemonLockInfo = serde_json::from_str(&raw)?;
    Ok(parsed)
}

/// Per-slot execution state projected by the daemon.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct SlotProjection {
    pub name: String,
    #[serde(default)]
    pub group: String,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub attempt: u32,
    #[serde(default)]
    pub started_at: Option<String>,
    #[serde(default)]
    pub finished_at: Option<String>,
    #[serde(default)]
    pub duration_ms: Option<u64>,
    #[serde(default)]
    pub summary: Option<String>,
    #[serde(default)]
    pub error_code: Option<String>,
    #[serde(default)]
    pub suggested_action: Option<String>,
    #[serde(flatten)]
    pub extra: Map<String, Value>,
}

/// Live token and USD cost projection for a run.
///
/// Aliases mirror the daemon's `CostProjection.to_dict()` wire keys.
/// `total_cost_usd` is `Option` because the daemon emits an explicit `null`
/// while spend is pending; a plain `f64` would fail the whole
/// `RunProjection` decode and silently drop every live update.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct CostProjection {
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub total_cost_usd: Option<f64>,
    #[serde(default, alias = "budget_usd")]
    pub budget_ceiling_usd: Option<f64>,
    #[serde(default, alias = "budget_remaining_usd")]
    pub remaining_budget_usd: Option<f64>,
    #[serde(default, alias = "input_tokens")]
    pub total_input_tokens: u64,
    #[serde(default, alias = "output_tokens")]
    pub total_output_tokens: u64,
    #[serde(flatten)]
    pub extra: Map<String, Value>,
}

/// Normalized completion progress projection.
///
/// `percent` is `Option` because the daemon emits `null` while the
/// denominator is unknown (`estimating: true`). Rendering that as `0%`
/// would invent progress the engine has not reported.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ProgressProjection {
    #[serde(default)]
    pub completed_units: u32,
    #[serde(default)]
    pub total_units: u32,
    #[serde(default)]
    pub unit_label: String,
    #[serde(default)]
    pub percent: Option<f64>,
    #[serde(flatten)]
    pub extra: Map<String, Value>,
}

/// Accept both plain decision-id strings and the daemon's structured option
/// objects (`{"id": ..., "label": ...}`). The `id` is exactly what
/// `interrupt.resolve` expects as `decision`, so callers keep working with a
/// flat list of ids while the wire shape is honored.
fn deserialize_interrupt_options<'de, D>(deserializer: D) -> Result<Vec<String>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let raw = Option::<Vec<Value>>::deserialize(deserializer)?.unwrap_or_default();
    let mut ids = Vec::with_capacity(raw.len());
    for item in raw {
        match item {
            Value::String(id) => ids.push(id),
            Value::Object(map) => {
                if let Some(Value::String(id)) = map.get("id") {
                    ids.push(id.clone());
                }
            }
            _ => {}
        }
    }
    Ok(ids)
}

/// Human-in-the-loop approval or clarification interrupt payload.
///
/// `prompt` aliases the daemon's `title` (the question or approval request)
/// and `context` aliases its `payload`.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct PendingInterrupt {
    #[serde(default)]
    pub interrupt_id: String,
    #[serde(default)]
    pub run_id: String,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub slot: Option<String>,
    #[serde(default, alias = "title")]
    pub prompt: String,
    #[serde(default, deserialize_with = "deserialize_interrupt_options")]
    pub options: Vec<String>,
    #[serde(default, alias = "payload")]
    pub context: Value,
    #[serde(flatten)]
    pub extra: Map<String, Value>,
}

/// Canonical run read-model snapshot shared between daemon and TUI.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct RunProjection {
    pub run_id: String,
    #[serde(default)]
    pub seq: u64,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub active_slot: Option<String>,
    #[serde(default)]
    pub slots: Vec<SlotProjection>,
    #[serde(default)]
    pub cost: CostProjection,
    #[serde(default)]
    pub progress: ProgressProjection,
    #[serde(default)]
    pub pending_interrupt: Option<PendingInterrupt>,
    #[serde(default)]
    pub error: Option<Value>,
    #[serde(default)]
    pub diff: Option<String>,
    #[serde(default)]
    pub blast_radius: Option<Value>,
    #[serde(default)]
    pub updated_at: String,
    #[serde(flatten)]
    pub extra: Map<String, Value>,
}

/// Intra-phase activity stream entry replayed and streamed per run.
///
/// The daemon names these fields `summary` and `payload`; without the
/// aliases every stream row rendered an empty message.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ActivityEvent {
    #[serde(default)]
    pub event_id: u64,
    #[serde(default)]
    pub run_id: String,
    #[serde(default)]
    pub slot: String,
    #[serde(default)]
    pub kind: String,
    #[serde(default, alias = "summary")]
    pub message: String,
    #[serde(default)]
    pub timestamp: String,
    #[serde(default, alias = "payload")]
    pub metadata: Value,
    #[serde(flatten)]
    pub extra: Map<String, Value>,
}

/// Cryptographic SHA-256 audit chain verification outcome.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct AuditVerifyResult {
    #[serde(default)]
    pub valid: bool,
    #[serde(default)]
    pub entries_checked: u64,
    #[serde(default)]
    pub head_hash: String,
    #[serde(default)]
    pub broken_at: Option<u64>,
    #[serde(flatten)]
    pub extra: Map<String, Value>,
}

/// Outbound commands sent from the UI loop to the background RPC worker.
#[derive(Debug, Clone)]
// Full outbound command vocabulary. `build_rpc_payload` already routes
// every variant; the TUI constructs the remainder in the deferred upgrade.
#[allow(dead_code)]
pub enum RpcCommand {
    Ping,
    ListRuns {
        status: Option<String>,
        limit: usize,
    },
    StartRun {
        repo: String,
        target: String,
        directive: String,
        band_override: Option<String>,
        budget_usd: Option<f64>,
        mode: String,
        verify: bool,
        apply: bool,
    },
    SubscribeRun {
        run_id: String,
        last_seq: Option<u64>,
        since_event_id: Option<u64>,
    },
    UnsubscribeRun {
        run_id: String,
    },
    FetchProjection {
        run_id: String,
    },
    PauseRun {
        run_id: String,
        reason: Option<String>,
    },
    ResumeRun {
        run_id: String,
    },
    CancelSlot {
        run_id: String,
        slot: String,
        reason: Option<String>,
    },
    CancelGroup {
        run_id: String,
        group: String,
        reason: Option<String>,
    },
    RetryCheckpoint {
        run_id: String,
        checkpoint_id: String,
        slot: String,
        mode: String,
        feedback: Option<String>,
    },
    ResolveInterrupt {
        run_id: String,
        interrupt_id: String,
        decision: String,
        payload: Value,
    },
    VerifyAudit {
        run_id: Option<String>,
        audit_path: Option<String>,
    },
    Custom {
        method: String,
        params: Value,
    },
}

/// Inbound notifications and responses pushed to the UI loop.
#[derive(Debug, Clone)]
// Every field here is decoded from a daemon notification. Dropping an
// unread field would discard wire data, so the full event is retained
// even where the current UI does not yet render it.
#[allow(dead_code)]
pub enum RpcEvent {
    Connected {
        ws_url: String,
    },
    Disconnected {
        reason: String,
    },
    Reconnecting {
        attempt: u32,
        backoff_ms: u64,
    },
    DaemonStatus {
        pid: u32,
        version: String,
        active_runs: Vec<String>,
    },
    RunStarted {
        run_id: String,
        projection: RunProjection,
    },
    RunsListed {
        runs: Vec<RunProjection>,
    },
    Subscribed {
        run_id: String,
        projection: RunProjection,
        events: Vec<ActivityEvent>,
    },
    ProjectionUpdated {
        run_id: String,
        seq: u64,
        projection: RunProjection,
    },
    ActivityReceived {
        run_id: String,
        event: ActivityEvent,
    },
    InterruptReceived {
        run_id: String,
        interrupt: PendingInterrupt,
    },
    InterruptResolved {
        run_id: String,
        interrupt_id: String,
    },
    AuditVerified {
        result: AuditVerifyResult,
    },
    ActionAcknowledged {
        method: String,
        payload: Value,
    },
    RpcError {
        method: Option<String>,
        code: i64,
        message: String,
        suggested_action: Option<String>,
        recoverable: bool,
    },
}

/// Non-blocking handle held by `App` to communicate with the background RPC task.
#[derive(Clone)]
pub struct RpcClientHandle {
    cmd_tx: mpsc::UnboundedSender<RpcCommand>,
}

impl RpcClientHandle {
    /// Queue an outbound command without blocking the 60fps render loop.
    pub fn send(&self, cmd: RpcCommand) -> bool {
        self.cmd_tx.send(cmd).is_ok()
    }
}

/// Spawn the background WebSocket JSON-RPC worker and return its command handle and event receiver.
pub fn spawn_rpc_client(
    config: RpcConnectionConfig,
) -> (RpcClientHandle, mpsc::UnboundedReceiver<RpcEvent>) {
    let (cmd_tx, cmd_rx) = mpsc::unbounded_channel();
    let (evt_tx, evt_rx) = mpsc::unbounded_channel();

    tokio::spawn(async move {
        run_connection_supervisor(config, cmd_rx, evt_tx).await;
    });

    (RpcClientHandle { cmd_tx }, evt_rx)
}

#[derive(Debug, Clone)]
struct PendingRequest {
    method: String,
    run_id_hint: Option<String>,
    interrupt_id_hint: Option<String>,
}

#[derive(Debug, Default)]
struct CursorTracker {
    active_run_id: Option<String>,
    last_seq: u64,
    last_event_id: u64,
}

impl CursorTracker {
    fn observe_projection(&mut self, run_id: &str, seq: u64) {
        if self.active_run_id.as_deref() == Some(run_id) {
            self.last_seq = self.last_seq.max(seq);
        }
    }

    fn observe_event(&mut self, run_id: &str, event_id: u64) {
        if self.active_run_id.as_deref() == Some(run_id) {
            self.last_event_id = self.last_event_id.max(event_id);
        }
    }

    fn switch_run(&mut self, run_id: String, last_seq: Option<u64>, since_event_id: Option<u64>) {
        if self.active_run_id.as_deref() != Some(run_id.as_str()) {
            self.active_run_id = Some(run_id);
            self.last_seq = last_seq.unwrap_or(0);
            self.last_event_id = since_event_id.unwrap_or(0);
        } else {
            if let Some(seq) = last_seq {
                self.last_seq = seq;
            }
            if let Some(ev_id) = since_event_id {
                self.last_event_id = ev_id;
            }
        }
    }
}

async fn run_connection_supervisor(
    config: RpcConnectionConfig,
    mut cmd_rx: mpsc::UnboundedReceiver<RpcCommand>,
    evt_tx: mpsc::UnboundedSender<RpcEvent>,
) {
    let mut cursor = CursorTracker {
        active_run_id: config.initial_run_id.clone(),
        last_seq: 0,
        last_event_id: 0,
    };
    let mut attempt: u32 = 0;

    loop {
        let endpoint = match config.resolve_endpoint() {
            Ok(pair) => pair,
            Err(err) => {
                attempt = attempt.saturating_add(1);
                let backoff = compute_backoff_ms(attempt);
                let _ = evt_tx.send(RpcEvent::Reconnecting {
                    attempt,
                    backoff_ms: backoff,
                });
                if wait_or_drain_closed(&mut cmd_rx, Duration::from_millis(backoff)).await {
                    return;
                }
                let _ = err;
                continue;
            }
        };

        let (ws_url, token) = endpoint;
        match establish_and_pump(&ws_url, &token, &mut cursor, &mut cmd_rx, &evt_tx).await {
            SessionExit::ChannelClosed => return,
            SessionExit::Disconnected(reason) => {
                let _ = evt_tx.send(RpcEvent::Disconnected { reason });
                attempt = attempt.saturating_add(1);
                let backoff = compute_backoff_ms(attempt);
                let _ = evt_tx.send(RpcEvent::Reconnecting {
                    attempt,
                    backoff_ms: backoff,
                });
                if wait_or_drain_closed(&mut cmd_rx, Duration::from_millis(backoff)).await {
                    return;
                }
            }
        }
    }
}

enum SessionExit {
    ChannelClosed,
    Disconnected(String),
}

async fn establish_and_pump(
    ws_url: &str,
    token: &str,
    cursor: &mut CursorTracker,
    cmd_rx: &mut mpsc::UnboundedReceiver<RpcCommand>,
    evt_tx: &mpsc::UnboundedSender<RpcEvent>,
) -> SessionExit {
    let mut request = match ws_url.into_client_request() {
        Ok(req) => req,
        Err(err) => return SessionExit::Disconnected(err.to_string()),
    };

    let bearer = format!("Bearer {}", token);
    let auth_header = match HeaderValue::from_str(&bearer) {
        Ok(val) => val,
        Err(err) => return SessionExit::Disconnected(err.to_string()),
    };
    request.headers_mut().insert("Authorization", auth_header);

    let (ws_stream, _) = match connect_async(request).await {
        Ok(conn) => conn,
        Err(err) => return SessionExit::Disconnected(err.to_string()),
    };

    let _ = evt_tx.send(RpcEvent::Connected {
        ws_url: ws_url.to_string(),
    });

    let (mut write, mut read) = ws_stream.split();
    let mut next_req_id: u64 = 1;
    let mut pending: HashMap<u64, PendingRequest> = HashMap::new();
    let mut heartbeat = interval(Duration::from_secs(15));

    if let Err(err) = dispatch_command(
        RpcCommand::Ping,
        &mut next_req_id,
        &mut pending,
        cursor,
        &mut write,
    )
    .await
    {
        return SessionExit::Disconnected(err);
    }

    if let Err(err) = dispatch_command(
        RpcCommand::ListRuns {
            status: None,
            limit: 25,
        },
        &mut next_req_id,
        &mut pending,
        cursor,
        &mut write,
    )
    .await
    {
        return SessionExit::Disconnected(err);
    }

    if let Some(run_id) = cursor.active_run_id.clone() {
        let replay_cmd = RpcCommand::SubscribeRun {
            run_id,
            last_seq: (cursor.last_seq > 0).then_some(cursor.last_seq),
            since_event_id: (cursor.last_event_id > 0).then_some(cursor.last_event_id),
        };
        if let Err(err) = dispatch_command(
            replay_cmd,
            &mut next_req_id,
            &mut pending,
            cursor,
            &mut write,
        )
        .await
        {
            return SessionExit::Disconnected(err);
        }
    }

    loop {
        tokio::select! {
            maybe_cmd = cmd_rx.recv() => {
                let Some(cmd) = maybe_cmd else {
                    let _ = write.send(Message::Close(None)).await;
                    return SessionExit::ChannelClosed;
                };
                if let Err(err) = dispatch_command(
                    cmd,
                    &mut next_req_id,
                    &mut pending,
                    cursor,
                    &mut write,
                ).await {
                    return SessionExit::Disconnected(err);
                }
            }
            maybe_frame = read.next() => {
                let Some(frame_res) = maybe_frame else {
                    return SessionExit::Disconnected("server closed WebSocket stream".to_string());
                };
                match frame_res {
                    Ok(Message::Text(text)) => {
                        handle_wire_text(text.as_str(), &mut pending, cursor, evt_tx);
                    }
                    Ok(Message::Binary(bin)) => {
                        if let Ok(text) = std::str::from_utf8(&bin) {
                            handle_wire_text(text, &mut pending, cursor, evt_tx);
                        }
                    }
                    Ok(Message::Ping(payload)) => {
                        if let Err(err) = write.send(Message::Pong(payload)).await {
                            return SessionExit::Disconnected(err.to_string());
                        }
                    }
                    Ok(Message::Pong(_)) | Ok(Message::Frame(_)) => {}
                    Ok(Message::Close(_)) => {
                        return SessionExit::Disconnected("daemon sent close frame".to_string());
                    }
                    Err(err) => {
                        return SessionExit::Disconnected(err.to_string());
                    }
                }
            }
            _ = heartbeat.tick() => {
                if let Err(err) = write.send(Message::Ping(Vec::new().into())).await {
                    return SessionExit::Disconnected(err.to_string());
                }
            }
        }
    }
}

async fn dispatch_command<S>(
    cmd: RpcCommand,
    next_req_id: &mut u64,
    pending: &mut HashMap<u64, PendingRequest>,
    cursor: &mut CursorTracker,
    write: &mut S,
) -> Result<(), String>
where
    S: SinkExt<Message> + Unpin,
    S::Error: ToString,
{
    let req_id = *next_req_id;
    *next_req_id = next_req_id.wrapping_add(1).max(1);

    let (method, params, run_id_hint, interrupt_id_hint) = build_rpc_payload(cmd, cursor);
    pending.insert(
        req_id,
        PendingRequest {
            method: method.clone(),
            run_id_hint,
            interrupt_id_hint,
        },
    );

    let envelope = json!({
        "jsonrpc": JSONRPC_VERSION,
        "id": req_id,
        "method": method,
        "params": params,
    });
    let serialized = envelope.to_string();
    write
        .send(Message::Text(serialized.into()))
        .await
        .map_err(|err| err.to_string())
}

fn build_rpc_payload(
    cmd: RpcCommand,
    cursor: &mut CursorTracker,
) -> (String, Value, Option<String>, Option<String>) {
    match cmd {
        RpcCommand::Ping => ("daemon.ping".to_string(), json!({}), None, None),
        RpcCommand::ListRuns { status, limit } => (
            "run.list".to_string(),
            json!({
                "status": status,
                "limit": limit,
            }),
            None,
            None,
        ),
        RpcCommand::StartRun {
            repo,
            target,
            directive,
            band_override,
            budget_usd,
            mode,
            verify,
            apply,
        } => (
            "run.start".to_string(),
            json!({
                "idempotency_key": next_idempotency_key("tui-start"),
                "repo": repo,
                "target": target,
                "directive": directive,
                "band_override": band_override,
                "budget_usd": budget_usd,
                "mode": mode,
                "verify": verify,
                "apply": apply,
            }),
            None,
            None,
        ),
        RpcCommand::SubscribeRun {
            run_id,
            last_seq,
            since_event_id,
        } => {
            cursor.switch_run(run_id.clone(), last_seq, since_event_id);
            (
                "run.subscribe".to_string(),
                json!({
                    "run_id": run_id,
                    "last_seq": last_seq,
                    "since_event_id": since_event_id,
                }),
                Some(run_id),
                None,
            )
        }
        RpcCommand::UnsubscribeRun { run_id } => {
            if cursor.active_run_id.as_deref() == Some(run_id.as_str()) {
                cursor.active_run_id = None;
                cursor.last_seq = 0;
                cursor.last_event_id = 0;
            }
            (
                "run.unsubscribe".to_string(),
                json!({ "run_id": run_id }),
                Some(run_id),
                None,
            )
        }
        RpcCommand::FetchProjection { run_id } => (
            "run.projection".to_string(),
            json!({ "run_id": run_id }),
            Some(run_id),
            None,
        ),
        RpcCommand::PauseRun { run_id, reason } => (
            "run.pause".to_string(),
            json!({
                "idempotency_key": next_idempotency_key("tui-pause"),
                "run_id": run_id,
                "reason": reason,
            }),
            Some(run_id),
            None,
        ),
        RpcCommand::ResumeRun { run_id } => (
            "run.resume".to_string(),
            json!({
                "idempotency_key": next_idempotency_key("tui-resume"),
                "run_id": run_id,
            }),
            Some(run_id),
            None,
        ),
        RpcCommand::CancelSlot {
            run_id,
            slot,
            reason,
        } => (
            "run.cancel_slot".to_string(),
            json!({
                "idempotency_key": next_idempotency_key("tui-cancel-slot"),
                "run_id": run_id,
                "slot": slot,
                "reason": reason,
            }),
            Some(run_id),
            None,
        ),
        RpcCommand::CancelGroup {
            run_id,
            group,
            reason,
        } => (
            "run.cancel_group".to_string(),
            json!({
                "idempotency_key": next_idempotency_key("tui-cancel-group"),
                "run_id": run_id,
                "group": group,
                "reason": reason,
            }),
            Some(run_id),
            None,
        ),
        RpcCommand::RetryCheckpoint {
            run_id,
            checkpoint_id,
            slot,
            mode,
            feedback,
        } => (
            "run.retry_checkpoint".to_string(),
            json!({
                "idempotency_key": next_idempotency_key("tui-retry"),
                "run_id": run_id,
                "checkpoint_id": checkpoint_id,
                "slot": slot,
                "mode": mode,
                "feedback": feedback,
            }),
            Some(run_id),
            None,
        ),
        RpcCommand::ResolveInterrupt {
            run_id,
            interrupt_id,
            decision,
            payload,
        } => (
            "interrupt.resolve".to_string(),
            json!({
                "idempotency_key": next_idempotency_key("tui-interrupt"),
                "run_id": run_id,
                "interrupt_id": interrupt_id,
                "decision": decision,
                "payload": payload,
                "decided_by": "tui_operator",
            }),
            Some(run_id),
            Some(interrupt_id),
        ),
        RpcCommand::VerifyAudit { run_id, audit_path } => (
            "audit.verify".to_string(),
            json!({
                "run_id": run_id,
                "audit_path": audit_path,
            }),
            run_id,
            None,
        ),
        RpcCommand::Custom { method, params } => (method, params, None, None),
    }
}

fn handle_wire_text(
    raw: &str,
    pending: &mut HashMap<u64, PendingRequest>,
    cursor: &mut CursorTracker,
    evt_tx: &mpsc::UnboundedSender<RpcEvent>,
) {
    let Ok(msg) = serde_json::from_str::<Value>(raw) else {
        return;
    };

    if let Some(req_id) = msg.get("id").and_then(Value::as_u64) {
        let req_meta = pending.remove(&req_id);
        let method_name = req_meta.as_ref().map(|m| m.method.clone());

        if let Some(err_obj) = msg.get("error") {
            let code = err_obj
                .get("code")
                .and_then(Value::as_i64)
                .unwrap_or(-32603);
            let message = err_obj
                .get("message")
                .and_then(Value::as_str)
                .unwrap_or("Unknown RPC error")
                .to_string();
            let data = err_obj.get("data");
            let suggested_action = data
                .and_then(|d| d.get("suggested_action"))
                .and_then(Value::as_str)
                .map(ToString::to_string);
            let recoverable = data
                .and_then(|d| d.get("recoverable"))
                .and_then(Value::as_bool)
                .unwrap_or(false);

            let _ = evt_tx.send(RpcEvent::RpcError {
                method: method_name,
                code,
                message,
                suggested_action,
                recoverable,
            });
            return;
        }

        let result = msg.get("result").cloned().unwrap_or(Value::Null);
        if let Some(meta) = req_meta {
            route_response(meta, result, cursor, evt_tx);
        }
        return;
    }

    if let Some(method) = msg.get("method").and_then(Value::as_str) {
        let params = msg.get("params").cloned().unwrap_or(Value::Null);
        route_notification(method, params, cursor, evt_tx);
    }
}

fn route_response(
    meta: PendingRequest,
    result: Value,
    cursor: &mut CursorTracker,
    evt_tx: &mpsc::UnboundedSender<RpcEvent>,
) {
    match meta.method.as_str() {
        "daemon.ping" => {
            let pid = result.get("pid").and_then(Value::as_u64).unwrap_or(0) as u32;
            let version = result
                .get("version")
                .and_then(Value::as_str)
                .unwrap_or("0.1.0")
                .to_string();
            let active_runs = result
                .get("active_runs")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(Value::as_str)
                        .map(ToString::to_string)
                        .collect()
                })
                .unwrap_or_default();
            let _ = evt_tx.send(RpcEvent::DaemonStatus {
                pid,
                version,
                active_runs,
            });
        }
        "run.start" => {
            if let Some(proj_val) = result.get("projection") {
                if let Ok(projection) = serde_json::from_value::<RunProjection>(proj_val.clone()) {
                    let run_id = projection.run_id.clone();
                    cursor.switch_run(run_id.clone(), Some(projection.seq), Some(0));
                    let _ = evt_tx.send(RpcEvent::RunStarted { run_id, projection });
                }
            }
        }
        "run.list" => {
            let runs = result
                .get("runs")
                .cloned()
                .and_then(|v| serde_json::from_value::<Vec<RunProjection>>(v).ok())
                .unwrap_or_default();
            let _ = evt_tx.send(RpcEvent::RunsListed { runs });
        }
        "run.subscribe" => {
            if let Some(proj_val) = result.get("projection") {
                if let Ok(projection) = serde_json::from_value::<RunProjection>(proj_val.clone()) {
                    let run_id = projection.run_id.clone();
                    let events = result
                        .get("events")
                        .cloned()
                        .and_then(|v| serde_json::from_value::<Vec<ActivityEvent>>(v).ok())
                        .unwrap_or_default();
                    cursor.observe_projection(&run_id, projection.seq);
                    if let Some(last_ev) = events.last() {
                        cursor.observe_event(&run_id, last_ev.event_id);
                    }
                    let _ = evt_tx.send(RpcEvent::Subscribed {
                        run_id,
                        projection,
                        events,
                    });
                }
            }
        }
        "run.projection" => {
            if let Some(proj_val) = result.get("projection") {
                if let Ok(projection) = serde_json::from_value::<RunProjection>(proj_val.clone()) {
                    let run_id = projection.run_id.clone();
                    let seq = projection.seq;
                    cursor.observe_projection(&run_id, seq);
                    let _ = evt_tx.send(RpcEvent::ProjectionUpdated {
                        run_id,
                        seq,
                        projection,
                    });
                }
            }
        }
        "interrupt.resolve" => {
            let run_id = meta.run_id_hint.unwrap_or_default();
            let interrupt_id = result
                .get("interrupt_id")
                .and_then(Value::as_str)
                .map(ToString::to_string)
                .or(meta.interrupt_id_hint)
                .unwrap_or_default();
            let _ = evt_tx.send(RpcEvent::InterruptResolved {
                run_id,
                interrupt_id,
            });
        }
        "audit.verify" => {
            if let Ok(verified) = serde_json::from_value::<AuditVerifyResult>(result) {
                let _ = evt_tx.send(RpcEvent::AuditVerified { result: verified });
            }
        }
        other => {
            let _ = evt_tx.send(RpcEvent::ActionAcknowledged {
                method: other.to_string(),
                payload: result,
            });
        }
    }
}

fn route_notification(
    method: &str,
    params: Value,
    cursor: &mut CursorTracker,
    evt_tx: &mpsc::UnboundedSender<RpcEvent>,
) {
    match method {
        "event.projection" => {
            let Some(proj_val) = params.get("projection") else {
                return;
            };
            let Ok(projection) = serde_json::from_value::<RunProjection>(proj_val.clone()) else {
                return;
            };
            let run_id = params
                .get("run_id")
                .and_then(Value::as_str)
                .map(ToString::to_string)
                .unwrap_or_else(|| projection.run_id.clone());
            let seq = params
                .get("seq")
                .and_then(Value::as_u64)
                .unwrap_or(projection.seq);
            cursor.observe_projection(&run_id, seq);
            let _ = evt_tx.send(RpcEvent::ProjectionUpdated {
                run_id,
                seq,
                projection,
            });
        }
        "event.activity" => {
            let Some(ev_val) = params.get("event") else {
                return;
            };
            let Ok(event) = serde_json::from_value::<ActivityEvent>(ev_val.clone()) else {
                return;
            };
            let run_id = params
                .get("run_id")
                .and_then(Value::as_str)
                .map(ToString::to_string)
                .unwrap_or_else(|| event.run_id.clone());
            cursor.observe_event(&run_id, event.event_id);
            let _ = evt_tx.send(RpcEvent::ActivityReceived { run_id, event });
        }
        "event.interrupt" => {
            let Some(intr_val) = params.get("interrupt") else {
                return;
            };
            let Ok(interrupt) = serde_json::from_value::<PendingInterrupt>(intr_val.clone()) else {
                return;
            };
            let run_id = params
                .get("run_id")
                .and_then(Value::as_str)
                .map(ToString::to_string)
                .unwrap_or_else(|| interrupt.run_id.clone());
            let _ = evt_tx.send(RpcEvent::InterruptReceived { run_id, interrupt });
        }
        _ => {}
    }
}

fn next_idempotency_key(prefix: &str) -> String {
    let seq = IDEMPOTENCY_COUNTER.fetch_add(1, Ordering::Relaxed);
    let now_nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    format!("{}-{:x}-{:x}", prefix, now_nanos, seq)
}

fn compute_backoff_ms(attempt: u32) -> u64 {
    let shift = attempt.saturating_sub(1).min(5);
    INITIAL_RECONNECT_BACKOFF_MS
        .saturating_mul(1u64 << shift)
        .min(MAX_RECONNECT_BACKOFF_MS)
}

async fn wait_or_drain_closed(
    cmd_rx: &mut mpsc::UnboundedReceiver<RpcCommand>,
    delay: Duration,
) -> bool {
    let sleep_fut = sleep(delay);
    tokio::pin!(sleep_fut);

    loop {
        tokio::select! {
            _ = &mut sleep_fut => return false,
            maybe_cmd = cmd_rx.recv() => {
                if maybe_cmd.is_none() {
                    return true;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn decodes_daemon_projection_with_pending_nulls() {
        let wire = json!({
            "run_id": "run-wire",
            "seq": 5,
            "status": "running",
            "active_slot": "analyst",
            "slots": [
                {"name": "recon", "group": "discovery", "status": "completed",
                 "attempt": 1, "duration_ms": 19851, "summary": "recon completed",
                 "error_code": null, "suggested_action": null}
            ],
            "cost": {
                "status": "pending",
                "total_cost_usd": null,
                "by_role": {},
                "input_tokens": 4200,
                "output_tokens": 950,
                "cached_tokens": 0,
                "budget_usd": 2.0,
                "budget_remaining_usd": 2.0
            },
            "progress": {
                "completed_units": 1,
                "total_units": 11,
                "unit_label": "phases",
                "percent": null,
                "phase_elapsed_ms": 0,
                "phase_estimated_ms": null,
                "estimating": true
            },
            "pending_interrupt": null,
            "error": null,
            "audit_verified": true,
            "updated_at": "2026-12-03T11:02:07.565929Z"
        });
        let proj: RunProjection =
            serde_json::from_value(wire).expect("daemon projection must decode");
        assert_eq!(proj.run_id, "run-wire");
        assert_eq!(proj.slots.len(), 1);
        assert_eq!(proj.cost.total_cost_usd, None);
        assert_eq!(proj.cost.budget_ceiling_usd, Some(2.0));
        assert_eq!(proj.cost.remaining_budget_usd, Some(2.0));
        assert_eq!(proj.cost.total_input_tokens, 4200);
        assert_eq!(proj.cost.total_output_tokens, 950);
        assert_eq!(proj.progress.percent, None);
        assert_eq!(proj.progress.total_units, 11);
    }

    #[test]
    fn decodes_settled_cost_and_structured_interrupt_options() {
        let wire = json!({
            "run_id": "run-settled",
            "seq": 9,
            "status": "interrupted",
            "cost": {"status": "settled", "total_cost_usd": 0.00125,
                     "input_tokens": 10, "output_tokens": 4},
            "progress": {"completed_units": 2, "total_units": 11, "percent": 18.18},
            "pending_interrupt": {
                "interrupt_id": "int-1",
                "run_id": "run-settled",
                "slot": "analyst",
                "kind": "clarification",
                "title": "Which module should be refactored?",
                "summary": "The analyst requires operator clarification.",
                "payload": {"question": "Which module?"},
                "options": [
                    {"id": "clarify", "label": "Provide Clarification",
                     "requires_input": true},
                    {"id": "abort", "label": "Abort Run", "is_destructive": true}
                ],
                "default_action": "abort",
                "status": "pending"
            }
        });
        let proj: RunProjection =
            serde_json::from_value(wire).expect("interrupted projection must decode");
        assert_eq!(proj.cost.total_cost_usd, Some(0.00125));
        assert_eq!(proj.progress.percent, Some(18.18));
        let intr = proj.pending_interrupt.expect("interrupt present");
        assert_eq!(intr.prompt, "Which module should be refactored?");
        assert_eq!(
            intr.options,
            vec!["clarify".to_string(), "abort".to_string()]
        );
        assert_eq!(intr.context["question"], "Which module?");
    }

    #[test]
    fn activity_summary_and_payload_populate_tui_fields() {
        let wire = json!({
            "event_id": 12,
            "run_id": "run-wire",
            "slot": "writer",
            "kind": "tool_call",
            "summary": "Applying AST edit step 2 of 4",
            "payload": {"tool_name": "ast_patch"},
            "timestamp": "2026-12-03T11:02:08Z"
        });
        let event: ActivityEvent =
            serde_json::from_value(wire).expect("daemon activity must decode");
        assert_eq!(event.message, "Applying AST edit step 2 of 4");
        assert_eq!(event.metadata["tool_name"], "ast_patch");
    }
}
