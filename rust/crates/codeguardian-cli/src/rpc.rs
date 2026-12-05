//! Async WebSocket JSON-RPC 2.0 client for communicating with the Python daemon on `ws://127.0.0.1:48910/rpc`.

use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::{bail, Context, Result};
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use tokio::net::TcpStream;
use tokio::sync::mpsc::UnboundedSender;
use tokio::time::timeout;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::header::{HeaderValue, AUTHORIZATION};
use tokio_tungstenite::tungstenite::http::Request;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::{connect_async, MaybeTlsStream, WebSocketStream};

use crate::cli::GlobalOpts;
use crate::daemon::{ensure_daemon_running, read_lockfile};

type WsStream = WebSocketStream<MaybeTlsStream<TcpStream>>;

const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
static IDEMPOTENCY_COUNTER: AtomicU64 = AtomicU64::new(1);

/// Structured JSON-RPC 2.0 error object returned by the daemon.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct JsonRpcErrorObj {
    pub code: i64,
    pub message: String,
    #[serde(default)]
    pub data: Option<Value>,
}
/// Typed error returned when a daemon RPC call fails with a structured JSON-RPC error.
#[derive(Debug, Clone)]
pub struct RpcCallError {
    pub code: i64,
    pub message: String,
    pub data: Option<Value>,
}

impl RpcCallError {
    /// Extract the domain `error_code` from the structured JSON-RPC `data` payload.
    pub fn error_code(&self) -> Option<&str> {
        self.data
            .as_ref()
            .and_then(|d| d.get("error_code"))
            .and_then(Value::as_str)
    }

    /// Extract the domain `category` from the structured JSON-RPC `data` payload.
    pub fn category(&self) -> Option<&str> {
        self.data
            .as_ref()
            .and_then(|d| d.get("category"))
            .and_then(Value::as_str)
    }
}

impl std::fmt::Display for RpcCallError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "RPC error [{}]: {}", self.code, self.message)
    }
}

impl std::error::Error for RpcCallError {}

/// Incoming WebSocket frame (either a matched response or an asynchronous event notification).
#[derive(Debug, Clone, Deserialize)]
struct IncomingFrame {
    #[serde(default)]
    id: Option<Value>,
    #[serde(default)]
    method: Option<String>,
    #[serde(default)]
    params: Option<Value>,
    #[serde(default)]
    result: Option<Value>,
    #[serde(default)]
    error: Option<JsonRpcErrorObj>,
}

/// Live stage, activity, or interrupt notification streamed from the daemon during a run.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RpcStreamEvent {
    pub method: String,
    pub stage_key: String,
    pub label: String,
    pub status: String,
    pub detail: Option<String>,
    pub raw: Value,
}

impl RpcStreamEvent {
    /// Parse a daemon JSON-RPC notification into a normalized `RpcStreamEvent`.
    pub fn from_notification(method: String, params: Value) -> Self {
        match method.as_str() {
            "event.projection" => Self::parse_projection_notification(method, params),
            "event.activity" => Self::parse_activity_notification(method, params),
            "event.interrupt" => Self::parse_interrupt_notification(method, params),
            _ => Self::parse_generic_notification(method, params),
        }
    }

    /// Return the associated `run_id` carried by the notification payload, if present.
    pub fn run_id(&self) -> Option<&str> {
        self.raw.get("run_id").and_then(Value::as_str)
    }

    /// Return the monotonic projection sequence number (`seq`), if present.
    #[allow(dead_code)]
    pub fn seq(&self) -> Option<u64> {
        self.raw.get("seq").and_then(Value::as_u64).or_else(|| {
            self.raw
                .get("projection")
                .and_then(|p| p.get("seq"))
                .and_then(Value::as_u64)
        })
    }

    /// Return the nested `projection` object for `event.projection` notifications.
    pub fn projection(&self) -> Option<&Value> {
        self.raw.get("projection")
    }

    /// Return the nested `event` object for `event.activity` notifications.
    pub fn activity(&self) -> Option<&Value> {
        self.raw.get("event")
    }

    /// Return the nested `interrupt` object for `event.interrupt` notifications.
    pub fn interrupt(&self) -> Option<&Value> {
        self.raw.get("interrupt")
    }

    fn parse_projection_notification(method: String, params: Value) -> Self {
        let proj = params.get("projection").unwrap_or(&params);

        let active_slot = proj
            .get("active_slot")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());

        let running_slot = proj
            .get("slots")
            .and_then(Value::as_array)
            .and_then(|slots| {
                slots
                    .iter()
                    .find(|s| s.get("status").and_then(Value::as_str) == Some("running"))
                    .or_else(|| {
                        slots.iter().rev().find(|s| {
                            matches!(
                                s.get("status").and_then(Value::as_str),
                                Some("completed" | "failed" | "cancelled")
                            )
                        })
                    })
            });

        let stage_key = active_slot
            .or_else(|| {
                running_slot
                    .and_then(|s| s.get("name"))
                    .and_then(Value::as_str)
            })
            .unwrap_or("pipeline")
            .to_string();

        let status = proj
            .get("status")
            .and_then(Value::as_str)
            .or_else(|| {
                running_slot
                    .and_then(|s| s.get("status"))
                    .and_then(Value::as_str)
            })
            .unwrap_or("running")
            .to_string();

        let detail = proj
            .get("error")
            .and_then(|err| err.get("message"))
            .and_then(Value::as_str)
            .map(ToString::to_string)
            .or_else(|| {
                running_slot
                    .and_then(|s| s.get("summary"))
                    .and_then(Value::as_str)
                    .map(ToString::to_string)
            })
            .or_else(|| format_progress_detail(proj.get("progress")));

        Self {
            method,
            label: stage_key.clone(),
            stage_key,
            status,
            detail,
            raw: params,
        }
    }

    fn parse_activity_notification(method: String, params: Value) -> Self {
        let event = params.get("event").unwrap_or(&params);

        let stage_key = first_non_empty_str(
            event,
            &[
                "slot",
                "slot_name",
                "phase",
                "stage",
                "node",
                "category",
                "kind",
            ],
        )
        .unwrap_or("activity")
        .to_string();

        let label = first_non_empty_str(event, &["title", "label", "kind", "event_type", "action"])
            .unwrap_or(&stage_key)
            .to_string();

        let status = first_non_empty_str(event, &["status", "state"])
            .unwrap_or("running")
            .to_string();

        let detail =
            first_non_empty_str(event, &["message", "detail", "summary"]).map(ToString::to_string);

        Self {
            method,
            stage_key,
            label,
            status,
            detail,
            raw: params,
        }
    }

    fn parse_interrupt_notification(method: String, params: Value) -> Self {
        let interrupt = params.get("interrupt").unwrap_or(&params);

        let stage_key =
            first_non_empty_str(interrupt, &["slot", "slot_name", "kind", "interrupt_type"])
                .unwrap_or("interrupt")
                .to_string();

        let label = first_non_empty_str(interrupt, &["title", "kind", "interrupt_type"])
            .unwrap_or("Operator Approval Required")
            .to_string();

        let detail = first_non_empty_str(
            interrupt,
            &["prompt", "message", "question", "summary", "interrupt_id"],
        )
        .map(ToString::to_string);

        Self {
            method,
            stage_key,
            label,
            status: "interrupted".to_string(),
            detail,
            raw: params,
        }
    }

    fn parse_generic_notification(method: String, params: Value) -> Self {
        let stage_key = first_non_empty_str(&params, &["stage", "node", "key"])
            .unwrap_or("agent")
            .to_string();

        let label = first_non_empty_str(&params, &["label", "title"])
            .unwrap_or(&stage_key)
            .to_string();

        let status = first_non_empty_str(&params, &["status", "state"])
            .unwrap_or("running")
            .to_string();

        let detail = first_non_empty_str(&params, &["detail", "message", "summary"])
            .map(ToString::to_string);

        Self {
            method,
            stage_key,
            label,
            status,
            detail,
            raw: params,
        }
    }
}

fn first_non_empty_str<'a>(obj: &'a Value, keys: &[&str]) -> Option<&'a str> {
    for key in keys {
        if let Some(val) = obj
            .get(*key)
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            return Some(val);
        }
    }
    None
}

fn format_progress_detail(progress: Option<&Value>) -> Option<String> {
    let prog = progress?;
    let completed = prog.get("completed_units").and_then(Value::as_u64)?;
    let total = prog.get("total_units").and_then(Value::as_u64)?;
    let unit = prog
        .get("unit_label")
        .and_then(Value::as_str)
        .unwrap_or("phases");
    match prog.get("percent").and_then(Value::as_f64) {
        Some(pct) => Some(format!("{completed}/{total} {unit} ({pct:.0}%)")),
        None => Some(format!("{completed}/{total} {unit}")),
    }
}

/// Generate a unique idempotency key for mutating RPC requests.
pub fn generate_idempotency_key(operation: &str) -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let pid = std::process::id();
    let seq = IDEMPOTENCY_COUNTER.fetch_add(1, Ordering::Relaxed);
    format!("cg-{operation}-{pid}-{nanos:x}-{seq}")
}

/// Ensure a JSON-RPC parameter payload includes a non-empty `idempotency_key`.
fn inject_idempotency_key(params: Value, operation: &str) -> Value {
    let key = generate_idempotency_key(operation);
    match params {
        Value::Object(mut map) => {
            let has_key = map
                .get("idempotency_key")
                .and_then(Value::as_str)
                .map(str::trim)
                .is_some_and(|s| !s.is_empty());
            if !has_key {
                map.insert("idempotency_key".to_string(), Value::String(key));
            }
            Value::Object(map)
        }
        Value::Null => {
            let mut map = Map::new();
            map.insert("idempotency_key".to_string(), Value::String(key));
            Value::Object(map)
        }
        other => other,
    }
}

/// Resolve the daemon bearer token from explicit input, environment, or lockfile on disk.
fn resolve_bearer_token(
    explicit_token: Option<&str>,
    lockfile_path: Option<&Path>,
) -> Option<String> {
    if let Some(tok) = explicit_token.map(str::trim).filter(|t| !t.is_empty()) {
        return Some(tok.to_string());
    }

    if let Ok(env_tok) = std::env::var("CODEGUARDIAN_DAEMON_TOKEN") {
        let trimmed = env_tok.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.to_string());
        }
    }

    let default_path = GlobalOpts::codeguardian_home().join("daemon.json");
    let target_path = lockfile_path.unwrap_or(&default_path);
    read_lockfile(target_path).and_then(|lock| lock.bearer_token().map(ToString::to_string))
}

/// Construct an HTTP WebSocket upgrade request with optional `Authorization: Bearer <token>`.
fn build_authenticated_ws_request(ws_url: &str, token: Option<&str>) -> Result<Request<()>> {
    let mut request = ws_url
        .into_client_request()
        .with_context(|| format!("invalid daemon WebSocket URL: {ws_url}"))?;

    if let Some(tok) = token.map(str::trim).filter(|t| !t.is_empty()) {
        let header_value = HeaderValue::from_str(&format!("Bearer {tok}"))
            .context("invalid bearer token for WebSocket Authorization header")?;
        request.headers_mut().insert(AUTHORIZATION, header_value);
    }

    Ok(request)
}

/// Return the newest run the daemon will actually accept a pause for.
///
/// Mirrors the daemon's pausable status set. Selecting on status here means
/// the CLI never targets a terminal run and reports the refusal itself
/// instead of spending a round-trip on a guaranteed rejection.
fn first_pausable_run_id(listed: &Value) -> Option<String> {
    listed
        .get("runs")
        .and_then(Value::as_array)?
        .iter()
        .find(|run| {
            matches!(
                run.get("status").and_then(Value::as_str),
                Some("running" | "idle")
            )
        })?
        .get("run_id")
        .and_then(Value::as_str)
        .map(str::to_string)
}

/// Async WebSocket JSON-RPC 2.0 client connected to the CodeGuardian daemon.
pub struct DaemonRpcClient {
    ws: WsStream,
    next_id: AtomicU64,
    endpoint: String,
}

#[allow(dead_code)]
impl DaemonRpcClient {
    /// Connect to an existing WebSocket endpoint (`ws://host:port/rpc`), resolving the bearer token
    /// from `CODEGUARDIAN_DAEMON_TOKEN` or `~/.codeguardian/daemon.json`.
    pub async fn connect(ws_url: &str) -> Result<Self> {
        let token = resolve_bearer_token(None, None);
        Self::connect_with_token(ws_url, token.as_deref()).await
    }

    /// Connect to an existing WebSocket endpoint using an explicit bearer token when supplied.
    pub async fn connect_with_token(ws_url: &str, token: Option<&str>) -> Result<Self> {
        let request = build_authenticated_ws_request(ws_url, token)?;
        let (ws, _) = timeout(CONNECT_TIMEOUT, connect_async(request))
            .await
            .with_context(|| format!("timed out connecting to daemon at {ws_url}"))?
            .with_context(|| format!("failed to connect to daemon WebSocket at {ws_url}"))?;

        Ok(Self {
            ws,
            next_id: AtomicU64::new(1),
            endpoint: ws_url.to_string(),
        })
    }

    /// Connect to the daemon, auto-spawning it first unless `--no-daemon` is set, and attaching
    /// the bearer token from `daemon.json`.
    pub async fn connect_or_spawn(opts: &GlobalOpts) -> Result<Self> {
        if opts.no_daemon {
            bail!("--no-daemon is active; cannot connect to background daemon");
        }
        let health = ensure_daemon_running(opts, false).await?;
        let lock_path = opts.resolved_lockfile();
        let token = resolve_bearer_token(health.token.as_deref(), Some(&lock_path));
        Self::connect_with_token(&health.ws_url, token.as_deref()).await
    }

    /// Return the connected WebSocket RPC endpoint URL.
    pub fn endpoint(&self) -> &str {
        &self.endpoint
    }

    /// Send a JSON-RPC 2.0 request and await its matching response frame.
    pub async fn call(&mut self, method: &str, params: Value) -> Result<Value> {
        self.call_streaming(method, params, None).await
    }

    /// Send a JSON-RPC 2.0 request, forwarding intermediate server notifications to `events_tx`.
    pub async fn call_streaming(
        &mut self,
        method: &str,
        params: Value,
        events_tx: Option<&UnboundedSender<RpcStreamEvent>>,
    ) -> Result<Value> {
        let req_id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let request = json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        });

        let encoded = serde_json::to_string(&request)?;
        self.ws
            .send(Message::Text(encoded.into()))
            .await
            .with_context(|| format!("failed sending RPC `{method}` to {}", self.endpoint))?;

        while let Some(frame_res) = self.ws.next().await {
            let msg = frame_res
                .with_context(|| format!("WebSocket error while awaiting `{method}` response"))?;

            let raw_text = match msg {
                Message::Text(t) => t.to_string(),
                Message::Binary(b) => String::from_utf8_lossy(&b).into_owned(),
                Message::Ping(payload) => {
                    let _ = self.ws.send(Message::Pong(payload)).await;
                    continue;
                }
                Message::Pong(_) | Message::Frame(_) => continue,
                Message::Close(_) => {
                    bail!("daemon closed WebSocket while awaiting `{method}`");
                }
            };

            let parsed: IncomingFrame = serde_json::from_str(&raw_text)
                .with_context(|| format!("invalid JSON-RPC frame from daemon: {raw_text}"))?;

            if parsed.id.is_none() {
                if let Some(notif_method) = parsed.method {
                    if let Some(tx) = events_tx {
                        let ev = RpcStreamEvent::from_notification(
                            notif_method,
                            parsed.params.unwrap_or(Value::Null),
                        );
                        let _ = tx.send(ev);
                    }
                }
                continue;
            }

            let matches_id = match &parsed.id {
                Some(Value::Number(n)) => n.as_u64() == Some(req_id),
                Some(Value::String(s)) => s == &req_id.to_string(),
                _ => false,
            };

            if !matches_id {
                continue;
            }

            if let Some(err) = parsed.error {
                return Err(RpcCallError {
                    code: err.code,
                    message: err.message,
                    data: err.data,
                }
                .into());
            }

            return Ok(parsed.result.unwrap_or(Value::Null));
        }

        bail!("connection ended before receiving response for `{method}`")
    }

    /// Ping the daemon (`daemon.ping`) and return its liveness metadata.
    pub async fn ping(&mut self) -> Result<Value> {
        self.call("daemon.ping", json!({})).await
    }

    /// Request graceful or forced daemon shutdown (`daemon.shutdown`).
    pub async fn shutdown(&mut self, force: bool) -> Result<Value> {
        self.call("daemon.shutdown", json!({ "force": force }))
            .await
    }

    /// Start an analysis or remediation run (`run.start`) and stream live events until terminal state.
    pub async fn start_run(
        &mut self,
        params: Value,
        events_tx: Option<&UnboundedSender<RpcStreamEvent>>,
    ) -> Result<Value> {
        self.run_and_watch("run.start", params, events_tx).await
    }

    /// Acknowledge a mutating run command, then subscribe and watch to terminal.
    ///
    /// Shared by `run.start` and `run.resume` so both report a finished run
    /// rather than the `running` acknowledgement. `events_tx` of `None`
    /// returns the acknowledgement immediately; that is the `--detach` path.
    async fn run_and_watch(
        &mut self,
        method: &str,
        params: Value,
        events_tx: Option<&UnboundedSender<RpcStreamEvent>>,
    ) -> Result<Value> {
        let payload = inject_idempotency_key(params, method);
        let start_val = self.call_streaming(method, payload, events_tx).await?;

        let Some(tx) = events_tx else {
            return Ok(start_val);
        };
        let Some(run_id) = start_val
            .get("run_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToString::to_string)
        else {
            return Ok(start_val);
        };

        if let Some(proj) = start_val.get("projection") {
            let _ = tx.send(RpcStreamEvent::from_notification(
                "event.projection".to_string(),
                json!({ "run_id": run_id, "projection": proj }),
            ));
        }

        let mut latest_projection = start_val.get("projection").cloned().unwrap_or(Value::Null);
        let subscribed = match self.subscribe_run(&run_id, None, Some(0)).await {
            Ok(sub_val) => {
                if let Some(events) = sub_val.get("events").and_then(Value::as_array) {
                    for ev in events {
                        let _ = tx.send(RpcStreamEvent::from_notification(
                            "event.activity".to_string(),
                            json!({ "run_id": run_id, "event": ev }),
                        ));
                    }
                }
                if let Some(proj) = sub_val.get("projection") {
                    latest_projection = proj.clone();
                    let _ = tx.send(RpcStreamEvent::from_notification(
                        "event.projection".to_string(),
                        json!({ "run_id": run_id, "projection": proj }),
                    ));
                }
                true
            }
            Err(_) => false,
        };

        if Self::is_terminal_projection(&latest_projection) {
            if subscribed {
                let _ = self.unsubscribe_run(&run_id).await;
            }
            return Ok(Self::merge_run_result(start_val, latest_projection));
        }

        let mut last_seq = latest_projection
            .get("seq")
            .and_then(Value::as_u64)
            .unwrap_or(0);

        loop {
            tokio::select! {
                frame_opt = self.ws.next(), if subscribed => {
                    let Some(frame_res) = frame_opt else {
                        break;
                    };
                    let msg = frame_res
                        .with_context(|| format!("WebSocket stream error while watching run `{run_id}`"))?;

                    let raw_text = match msg {
                        Message::Text(t) => t.to_string(),
                        Message::Binary(b) => String::from_utf8_lossy(&b).into_owned(),
                        Message::Ping(payload) => {
                            let _ = self.ws.send(Message::Pong(payload)).await;
                            continue;
                        }
                        Message::Pong(_) | Message::Frame(_) => continue,
                        Message::Close(_) => break,
                    };

                    let Ok(parsed) = serde_json::from_str::<IncomingFrame>(&raw_text) else {
                        continue;
                    };
                    if parsed.id.is_some() {
                        continue;
                    }
                    let Some(notif_method) = parsed.method else {
                        continue;
                    };

                    let ev = RpcStreamEvent::from_notification(
                        notif_method,
                        parsed.params.unwrap_or(Value::Null),
                    );
                    if let Some(ev_rid) = ev.run_id() {
                        if ev_rid != run_id {
                            continue;
                        }
                    }

                    let mut terminal = false;
                    if ev.method == "event.projection" {
                        let proj = ev.projection().cloned().unwrap_or_else(|| ev.raw.clone());
                        if let Some(seq) = proj.get("seq").and_then(Value::as_u64) {
                            last_seq = last_seq.max(seq);
                        }
                        terminal = Self::is_terminal_projection(&proj);
                        latest_projection = proj;
                    } else if ev.method == "event.interrupt" {
                        terminal = true;
                    }

                    let _ = tx.send(ev);
                    if terminal {
                        break;
                    }
                }
                _ = tokio::time::sleep(std::time::Duration::from_millis(250)) => {
                    let Ok(proj_wrap) = self.get_run_projection(&run_id).await else {
                        break;
                    };
                    let proj = proj_wrap
                        .get("projection")
                        .cloned()
                        .unwrap_or(proj_wrap);
                    let seq = proj.get("seq").and_then(Value::as_u64).unwrap_or(last_seq);
                    let terminal = Self::is_terminal_projection(&proj);

                    if seq > last_seq || terminal {
                        last_seq = seq;
                        latest_projection = proj.clone();
                        let _ = tx.send(RpcStreamEvent::from_notification(
                            "event.projection".to_string(),
                            json!({ "run_id": run_id, "projection": proj }),
                        ));
                    }
                    if terminal {
                        break;
                    }
                }
            }
        }

        if subscribed {
            let _ = self.unsubscribe_run(&run_id).await;
        }
        Ok(Self::merge_run_result(start_val, latest_projection))
    }

    fn is_terminal_projection(proj: &Value) -> bool {
        matches!(
            proj.get("status").and_then(Value::as_str),
            Some("completed" | "failed" | "cancelled" | "paused" | "stopped" | "interrupted")
        )
    }

    fn merge_run_result(mut start_val: Value, latest_projection: Value) -> Value {
        let expected = start_val.get("run_id").and_then(Value::as_str);
        let actual = latest_projection.get("run_id").and_then(Value::as_str);
        if let (Some(expected), Some(actual)) = (expected, actual) {
            if expected != actual {
                return start_val;
            }
        }
        let status = latest_projection
            .get("status")
            .and_then(Value::as_str)
            .unwrap_or("completed");
        let passed = status == "completed";

        if let Some(obj) = start_val.as_object_mut() {
            obj.insert("status".to_string(), Value::String(status.to_string()));
            obj.insert("passed".to_string(), Value::Bool(passed));
            if let Some(summary) = latest_projection.get("summary").cloned() {
                obj.insert("summary".to_string(), summary);
            }
            if let Some(err) = latest_projection.get("error").cloned() {
                if !err.is_null() {
                    obj.insert("error".to_string(), err);
                }
            }
            obj.insert("projection".to_string(), latest_projection);
        }
        start_val
    }

    /// Resume a paused or interrupted run (`run.resume`) with idempotency protection.
    pub async fn resume_run(
        &mut self,
        params: Value,
        events_tx: Option<&UnboundedSender<RpcStreamEvent>>,
    ) -> Result<Value> {
        self.run_and_watch("run.resume", params, events_tx).await
    }

    /// Pause an active run at the next phase boundary (`run.pause`) with idempotency protection.
    pub async fn pause_run(&mut self, run_id: Option<&str>) -> Result<Value> {
        let payload = inject_idempotency_key(json!({ "run_id": run_id }), "run.pause");
        self.call("run.pause", payload).await
    }

    /// Pause an active run with an explicit operator reason (`run.pause`).
    pub async fn pause_run_with_reason(
        &mut self,
        run_id: &str,
        reason: Option<&str>,
    ) -> Result<Value> {
        let payload = inject_idempotency_key(
            json!({
                "run_id": run_id,
                "reason": reason,
            }),
            "run.pause",
        );
        self.call("run.pause", payload).await
    }

    /// Fetch the live or persisted projection for a single run (`run.projection`).
    pub async fn get_run_projection(&mut self, run_id: &str) -> Result<Value> {
        self.call("run.projection", json!({ "run_id": run_id }))
            .await
    }

    /// Fetch a bounded unified-diff excerpt for a run (`run.diff_excerpt`).
    pub async fn diff_excerpt(&mut self, run_id: &str, max_lines: usize) -> Result<Value> {
        self.call(
            "run.diff_excerpt",
            json!({ "run_id": run_id, "max_lines": max_lines }),
        )
        .await
    }

    /// List recent runs filtered by optional status (`run.list`).
    pub async fn list_runs(&mut self, status: Option<&str>, limit: usize) -> Result<Value> {
        self.call(
            "run.list",
            json!({
                "status": status,
                "limit": limit,
            }),
        )
        .await
    }

    /// Resolve the most recent run identifier, optionally filtered by status.
    pub async fn latest_run_id(&mut self) -> Result<Option<String>> {
        let payload = self.list_runs(None, 20).await?;
        Ok(first_pausable_run_id(&payload))
    }

    /// Subscribe to real-time projection, activity, and interrupt events for `run_id` (`run.subscribe`).
    pub async fn subscribe_run(
        &mut self,
        run_id: &str,
        last_seq: Option<u64>,
        since_event_id: Option<u64>,
    ) -> Result<Value> {
        self.call(
            "run.subscribe",
            json!({
                "run_id": run_id,
                "last_seq": last_seq,
                "since_event_id": since_event_id,
            }),
        )
        .await
    }

    /// Unsubscribe from real-time notifications for `run_id` (`run.unsubscribe`).
    pub async fn unsubscribe_run(&mut self, run_id: &str) -> Result<Value> {
        self.call("run.unsubscribe", json!({ "run_id": run_id }))
            .await
    }

    /// Cancel an individual execution slot within an active run (`run.cancel_slot`).
    pub async fn cancel_slot(
        &mut self,
        run_id: &str,
        slot: &str,
        reason: Option<&str>,
    ) -> Result<Value> {
        let payload = inject_idempotency_key(
            json!({
                "run_id": run_id,
                "slot": slot,
                "reason": reason,
            }),
            "run.cancel_slot",
        );
        self.call("run.cancel_slot", payload).await
    }

    /// Cancel all pending/running slots in a stage group (`run.cancel_group`).
    pub async fn cancel_group(
        &mut self,
        run_id: &str,
        group: &str,
        reason: Option<&str>,
    ) -> Result<Value> {
        let payload = inject_idempotency_key(
            json!({
                "run_id": run_id,
                "group": group,
                "reason": reason,
            }),
            "run.cancel_group",
        );
        self.call("run.cancel_group", payload).await
    }

    /// Retry a slot from a recorded checkpoint (`run.retry_checkpoint`).
    pub async fn retry_checkpoint(
        &mut self,
        run_id: &str,
        checkpoint_id: &str,
        slot: &str,
        mode: &str,
        feedback: Option<&str>,
    ) -> Result<Value> {
        let payload = inject_idempotency_key(
            json!({
                "run_id": run_id,
                "checkpoint_id": checkpoint_id,
                "slot": slot,
                "mode": mode,
                "feedback": feedback,
            }),
            "run.retry_checkpoint",
        );
        self.call("run.retry_checkpoint", payload).await
    }

    /// Resolve a pending human-in-the-loop interrupt (`interrupt.resolve`).
    pub async fn resolve_interrupt(
        &mut self,
        run_id: &str,
        interrupt_id: &str,
        decision: &str,
        payload: Option<Value>,
        decided_by: Option<&str>,
    ) -> Result<Value> {
        let params = inject_idempotency_key(
            json!({
                "run_id": run_id,
                "interrupt_id": interrupt_id,
                "decision": decision,
                "payload": payload,
                "decided_by": decided_by,
            }),
            "interrupt.resolve",
        );
        self.call("interrupt.resolve", params).await
    }

    /// Verify the cryptographic audit chain via the daemon (`audit.verify`).
    pub async fn verify_audit(
        &mut self,
        run_id: Option<&str>,
        audit_path: Option<&str>,
    ) -> Result<Value> {
        self.call(
            "audit.verify",
            json!({
                "run_id": run_id,
                "audit_path": audit_path,
            }),
        )
        .await
    }

    /// List procedural skills filtered by optional lifecycle state (`skill.list`).
    pub async fn list_skills(&mut self, state: Option<&str>, limit: usize) -> Result<Value> {
        self.call(
            "skill.list",
            json!({
                "state": state,
                "limit": limit,
            }),
        )
        .await
    }

    /// Retrieve detailed metadata, provenance, and negative records for a skill (`skill.show`).
    pub async fn show_skill(&mut self, name: &str) -> Result<Value> {
        self.call("skill.show", json!({ "name": name })).await
    }

    /// Promote a procedural skill to a target lifecycle state (`skill.promote`).
    pub async fn promote_skill(&mut self, name: &str, target_state: Option<&str>) -> Result<Value> {
        let payload = inject_idempotency_key(
            json!({
                "name": name,
                "target_state": target_state,
            }),
            "skill.promote",
        );
        self.call("skill.promote", payload).await
    }

    /// Retire a procedural skill (`skill.retire`).
    pub async fn retire_skill(&mut self, name: &str, reason: Option<&str>) -> Result<Value> {
        let payload = inject_idempotency_key(
            json!({
                "name": name,
                "reason": reason,
            }),
            "skill.retire",
        );
        self.call("skill.retire", payload).await
    }

    /// List rejected procedural skill candidates (`skill.rejected`).
    pub async fn list_rejected_skills(&mut self, limit: usize) -> Result<Value> {
        self.call("skill.rejected", json!({ "limit": limit })).await
    }

    /// Query the procedural skill dependency subgraph (`skill.graph`).
    pub async fn get_skill_graph(&mut self, root: Option<&str>) -> Result<Value> {
        self.call("skill.graph", json!({ "root": root })).await
    }

    /// Close the WebSocket connection cleanly.
    pub async fn close(mut self) {
        let _ = self.ws.close(None).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_projection_notification() {
        let raw = json!({
            "run_id": "run-abc123",
            "seq": 4,
            "projection": {
                "run_id": "run-abc123",
                "seq": 4,
                "status": "running",
                "active_slot": "blast",
                "slots": [
                    { "name": "recon", "status": "completed" },
                    { "name": "blast", "status": "running", "summary": "Analyzing callers" }
                ],
                "progress": {
                    "completed_units": 1,
                    "total_units": 10,
                    "unit_label": "phases",
                    "percent": 10.0
                }
            }
        });

        let ev = RpcStreamEvent::from_notification("event.projection".to_string(), raw);
        assert_eq!(ev.stage_key, "blast");
        assert_eq!(ev.status, "running");
        assert_eq!(ev.detail.as_deref(), Some("Analyzing callers"));
        assert_eq!(ev.run_id(), Some("run-abc123"));
        assert_eq!(ev.seq(), Some(4));
    }
    #[test]
    fn interrupted_is_terminal() {
        assert!(DaemonRpcClient::is_terminal_projection(
            &json!({"status": "interrupted"})
        ));
        assert!(!DaemonRpcClient::is_terminal_projection(
            &json!({"status": "running"})
        ));
    }

    #[test]
    fn merge_rejects_foreign_projection() {
        let start = json!({"run_id": "run-a", "status": "running"});
        let foreign = json!({"run_id": "run-b", "status": "failed"});
        assert_eq!(
            DaemonRpcClient::merge_run_result(start.clone(), foreign),
            start
        );
        let own = json!({"run_id": "run-a", "status": "completed"});
        let merged = DaemonRpcClient::merge_run_result(start, own);
        assert_eq!(merged["status"], "completed");
        assert_eq!(merged["passed"], true);
    }
    #[test]
    fn parses_activity_and_interrupt_notifications() {
        let act_raw = json!({
            "run_id": "run-abc123",
            "event": {
                "event_id": 12,
                "slot": "writer",
                "title": "Synthesizing patch",
                "status": "running",
                "message": "Editing src/lib.rs"
            }
        });
        let act = RpcStreamEvent::from_notification("event.activity".to_string(), act_raw);
        assert_eq!(act.stage_key, "writer");
        assert_eq!(act.label, "Synthesizing patch");
        assert_eq!(act.detail.as_deref(), Some("Editing src/lib.rs"));

        let intr_raw = json!({
            "run_id": "run-abc123",
            "interrupt": {
                "interrupt_id": "intr-01",
                "slot": "sandbox_verify",
                "kind": "risk_gate",
                "prompt": "Approve high-blast patch application?"
            }
        });
        let intr = RpcStreamEvent::from_notification("event.interrupt".to_string(), intr_raw);
        assert_eq!(intr.stage_key, "sandbox_verify");
        assert_eq!(intr.status, "interrupted");
        assert_eq!(
            intr.detail.as_deref(),
            Some("Approve high-blast patch application?")
        );
    }

    #[test]
    fn injects_idempotency_key_without_overwriting_existing() {
        let generated = inject_idempotency_key(json!({ "run_id": "run-1" }), "run.pause");
        assert!(generated
            .get("idempotency_key")
            .and_then(Value::as_str)
            .is_some_and(|k| k.starts_with("cg-run.pause-")));

        let preserved = inject_idempotency_key(
            json!({ "run_id": "run-1", "idempotency_key": "custom-key-42" }),
            "run.pause",
        );
        assert_eq!(
            preserved.get("idempotency_key").and_then(Value::as_str),
            Some("custom-key-42")
        );
    }

    #[test]
    fn builds_websocket_request_with_bearer_header() {
        let req = build_authenticated_ws_request("ws://127.0.0.1:48910/rpc", Some("tok-xyz"))
            .expect("request builds cleanly");
        assert_eq!(
            req.headers()
                .get(AUTHORIZATION)
                .and_then(|v| v.to_str().ok()),
            Some("Bearer tok-xyz")
        );
    }

    #[test]
    fn pausable_selection_skips_terminal_runs() {
        let listed = json!({"runs": [
            {"run_id": "run-done", "status": "completed"},
            {"run_id": "run-failed", "status": "failed"},
            {"run_id": "run-live", "status": "running"}
        ]});
        assert_eq!(first_pausable_run_id(&listed).as_deref(), Some("run-live"));
    }

    #[test]
    fn pausable_selection_accepts_idle_and_rejects_all_terminal() {
        let idle = json!({"runs": [{"run_id": "run-idle", "status": "idle"}]});
        assert_eq!(first_pausable_run_id(&idle).as_deref(), Some("run-idle"));
        let dead = json!({"runs": [
            {"run_id": "a", "status": "failed"},
            {"run_id": "b", "status": "paused"},
            {"run_id": "c", "status": "stopped"}
        ]});
        assert!(first_pausable_run_id(&dead).is_none());
        assert!(first_pausable_run_id(&json!({"runs": []})).is_none());
    }
}
