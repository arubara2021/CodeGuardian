//! Pure reducer from daemon stream events into the inline view model.
//!
//! Presentation groups (`recon`, `blast`, `plan`, `swarm`, `output`) are a
//! rendering concern only. They bucket real `RunProjection` slots; no engine
//! stage is invented. Fields the projection does not carry stay `None` rather
//! than being fabricated.

use serde_json::Value;

use crate::rpc::RpcStreamEvent;

/// Lifecycle state of one rendered step.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StepState {
    Pending,
    Running,
    Done,
    Failed,
    Cancelled,
    Skipped,
}

impl StepState {
    fn from_status(raw: &str) -> Self {
        match raw {
            "completed" | "passed" | "success" => Self::Done,
            "running" | "active" => Self::Running,
            "failed" | "error" => Self::Failed,
            "cancelled" => Self::Cancelled,
            "skipped" => Self::Skipped,
            _ => Self::Pending,
        }
    }

    /// True once the step can no longer change.
    pub fn is_settled(self) -> bool {
        !matches!(self, Self::Pending | Self::Running)
    }
}

/// One projection slot, reduced to renderable facts.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SlotFacts {
    pub name: String,
    pub state: StepState,
    pub attempt: u32,
    pub duration_ms: Option<u64>,
    pub summary: Option<String>,
    #[allow(dead_code)]
    pub error_code: Option<String>,
}

/// A presentation group row in the pipeline tree.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StageRow {
    pub key: String,
    pub label: String,
    pub state: StepState,
    pub duration_ms: Option<u64>,
    pub members: Vec<String>,
}

/// A concurrent worker branch beneath the swarm row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorkerRow {
    pub slot: String,
    pub label: String,
    pub state: StepState,
    pub attempt: u32,
    pub duration_ms: Option<u64>,
    pub detail: Option<String>,
}

/// One verification gate pill.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct GatePill {
    pub index: usize,
    pub state: StepState,
}

/// Honest completion metrics; `percent` is `None` while estimating.
#[derive(Debug, Clone, PartialEq)]
pub struct ProgressView {
    pub completed: usize,
    pub total: usize,
    pub percent: Option<f64>,
    pub estimating: bool,
}

impl Default for ProgressView {
    fn default() -> Self {
        Self {
            completed: 0,
            total: 0,
            percent: None,
            estimating: true,
        }
    }
}

/// Live cost accounting. `total_usd` stays `None` while spend is pending.
#[derive(Debug, Clone, PartialEq)]
pub struct CostView {
    pub status: String,
    pub total_usd: Option<f64>,
    pub budget_usd: Option<f64>,
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub settled_calls: u64,
    pub unpriced_calls: u64,
}

impl Default for CostView {
    fn default() -> Self {
        Self {
            status: "pending".to_string(),
            total_usd: None,
            budget_usd: None,
            input_tokens: 0,
            output_tokens: 0,
            settled_calls: 0,
            unpriced_calls: 0,
        }
    }
}

impl CostView {
    /// Total tokens the run actually consumed, whether priced or not.
    pub fn total_tokens(&self) -> u64 {
        self.input_tokens + self.output_tokens
    }
}

/// Structured failure surfaced beneath the tree.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ErrorView {
    pub code: String,
    pub message: String,
    pub suggested_action: Option<String>,
}

/// Pending human-in-the-loop gate.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InterruptView {
    pub interrupt_id: String,
    pub kind: String,
    pub prompt: String,
}

/// Caller-supplied facts the projection deliberately excludes.
///
/// The CLI knows the requested target; blast score and diff statistics come
/// from local analysis or a later bounded RPC. Unknown values remain `None`.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct RunContext {
    pub target: Option<String>,
    pub posture: Option<String>,
    pub risk_score: Option<f64>,
    pub band: Option<String>,
    pub daemon_latency_ms: Option<f64>,
}

/// Complete inline view model.
#[derive(Debug, Clone, PartialEq)]
pub struct InlineState {
    pub run_id: Option<String>,
    pub status: String,
    pub seq: u64,
    pub active_slot: Option<String>,
    pub stages: Vec<StageRow>,
    pub workers: Vec<WorkerRow>,
    pub gates: Vec<GatePill>,
    pub progress: ProgressView,
    pub cost: CostView,
    pub sealed: bool,
    pub error: Option<ErrorView>,
    pub interrupt: Option<InterruptView>,
    pub context: RunContext,
    pub last_activity: Option<String>,
    pub elapsed_ms: u64,
    pub terminal: bool,
}

impl Default for InlineState {
    fn default() -> Self {
        Self {
            run_id: None,
            status: "idle".to_string(),
            seq: 0,
            active_slot: None,
            stages: Vec::new(),
            workers: Vec::new(),
            gates: Vec::new(),
            progress: ProgressView::default(),
            cost: CostView::default(),
            sealed: false,
            error: None,
            interrupt: None,
            context: RunContext::default(),
            last_activity: None,
            elapsed_ms: 0,
            terminal: false,
        }
    }
}

/// Presentation grouping: `(key, label, member slots)`.
const GROUPS: [(&str, &str, &[&str]); 5] = [
    ("recon", "recon", &["recon"]),
    ("blast", "blast", &["blast"]),
    ("plan", "plan", &["analyst", "tester"]),
    (
        "swarm",
        "swarm",
        &[
            "writer",
            "sandbox_verify",
            "verifier_correctness",
            "verifier_security",
            "verifier_contract",
        ],
    ),
    ("output", "output", &["skill_curator", "project_test_suite"]),
];

/// Verification slots that become gate pills, in evaluation order.
const GATE_SLOTS: [&str; 4] = [
    "sandbox_verify",
    "verifier_correctness",
    "verifier_security",
    "verifier_contract",
];

/// Display aliases for worker branches. Underlying slot names are preserved.
fn worker_label(slot: &str) -> Option<&'static str> {
    match slot {
        "writer" => Some("patcher"),
        "sandbox_verify" => Some("verifier"),
        "verifier_correctness" => Some("correctness"),
        "verifier_security" => Some("security"),
        "verifier_contract" => Some("contract"),
        "skill_curator" => Some("auditor"),
        _ => None,
    }
}

fn text(value: Option<&Value>) -> Option<String> {
    value
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
}

fn is_terminal(status: &str) -> bool {
    matches!(
        status,
        "completed" | "failed" | "cancelled" | "paused" | "stopped" | "interrupted"
    )
}

/// Aggregate a group's state from its member slots.
fn group_state(members: &[&SlotFacts]) -> StepState {
    if members.is_empty() {
        return StepState::Pending;
    }
    if members.iter().any(|s| s.state == StepState::Failed) {
        return StepState::Failed;
    }
    if members.iter().any(|s| s.state == StepState::Running) {
        return StepState::Running;
    }
    if members.iter().all(|s| s.state.is_settled()) {
        if members.iter().any(|s| s.state == StepState::Cancelled) {
            return StepState::Cancelled;
        }
        return StepState::Done;
    }
    StepState::Pending
}

impl InlineState {
    /// Attach caller-known facts before or during streaming.
    pub fn set_context(&mut self, context: RunContext) {
        self.context = context;
    }

    /// Advance the wall clock. The engine owns time; the reducer stays pure.
    pub fn tick(&mut self, elapsed_ms: u64) {
        if !self.terminal {
            self.elapsed_ms = elapsed_ms;
        }
    }

    /// True while any step is still in flight.
    pub fn is_busy(&self) -> bool {
        !self.terminal
            && (self.status == "running"
                || self.stages.iter().any(|s| s.state == StepState::Running))
    }

    /// Fold one daemon notification into the view model.
    pub fn apply(&mut self, event: &RpcStreamEvent) {
        if let Some(incoming) = event.run_id() {
            if let Some(existing) = self.run_id.as_deref() {
                if existing != incoming {
                    return;
                }
            }
        }
        match event.method.as_str() {
            "event.projection" => {
                if let Some(proj) = event.projection() {
                    self.apply_projection(proj);
                }
            }
            "event.activity" => {
                let activity = event.activity().unwrap_or(&event.raw);
                self.last_activity = text(activity.get("message"))
                    .or_else(|| text(activity.get("title")))
                    .or_else(|| event.detail.clone());
            }
            "event.interrupt" => {
                let interrupt = event.interrupt().unwrap_or(&event.raw);
                self.interrupt = Some(InterruptView {
                    interrupt_id: text(interrupt.get("interrupt_id"))
                        .or_else(|| text(interrupt.get("id")))
                        .unwrap_or_else(|| "pending".to_string()),
                    kind: text(interrupt.get("kind")).unwrap_or_else(|| "approval".to_string()),
                    prompt: text(interrupt.get("prompt"))
                        .or_else(|| text(interrupt.get("message")))
                        .or_else(|| text(interrupt.get("question")))
                        .unwrap_or_else(|| "Operator approval required".to_string()),
                });
                self.status = "interrupted".to_string();
                self.terminal = true;
            }
            _ => {}
        }
    }

    /// Hydrate or update from a full `RunProjection` snapshot.
    pub fn apply_projection(&mut self, proj: &Value) {
        let seq = proj.get("seq").and_then(Value::as_u64).unwrap_or(0);
        if seq != 0 && seq < self.seq {
            return;
        }
        self.seq = seq;
        self.run_id = text(proj.get("run_id")).or_else(|| self.run_id.clone());
        self.status = text(proj.get("status")).unwrap_or_else(|| "running".to_string());
        self.active_slot = text(proj.get("active_slot"));
        self.terminal = is_terminal(&self.status);
        self.sealed = proj
            .get("audit_verified")
            .and_then(Value::as_bool)
            .unwrap_or(false);

        let slots = Self::read_slots(proj);
        self.stages = Self::build_stages(&slots);
        self.workers = Self::build_workers(&slots);
        self.gates = Self::build_gates(&slots);
        self.progress = Self::read_progress(proj);
        self.cost = Self::read_cost(proj);
        self.error = Self::read_error(proj);
        if !self.terminal {
            self.interrupt = None;
        }
    }

    fn read_slots(proj: &Value) -> Vec<SlotFacts> {
        proj.get("slots")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(|slot| {
                        let name = text(slot.get("name"))?;
                        Some(SlotFacts {
                            name,
                            state: StepState::from_status(
                                slot.get("status")
                                    .and_then(Value::as_str)
                                    .unwrap_or("pending"),
                            ),
                            attempt: slot.get("attempt").and_then(Value::as_u64).unwrap_or(0)
                                as u32,
                            duration_ms: slot.get("duration_ms").and_then(Value::as_u64),
                            summary: text(slot.get("summary")),
                            error_code: text(slot.get("error_code")),
                        })
                    })
                    .collect()
            })
            .unwrap_or_default()
    }

    fn build_stages(slots: &[SlotFacts]) -> Vec<StageRow> {
        let mut rows = Vec::new();
        for (key, label, names) in GROUPS {
            let members: Vec<&SlotFacts> = slots
                .iter()
                .filter(|slot| names.contains(&slot.name.as_str()))
                .collect();
            if members.is_empty() {
                continue;
            }
            let duration = members
                .iter()
                .filter_map(|m| m.duration_ms)
                .fold(None, |acc: Option<u64>, ms| Some(acc.unwrap_or(0) + ms));
            rows.push(StageRow {
                key: (*key).to_string(),
                label: (*label).to_string(),
                state: group_state(&members),
                duration_ms: duration,
                members: members.iter().map(|m| m.name.clone()).collect(),
            });
        }
        rows
    }

    fn build_workers(slots: &[SlotFacts]) -> Vec<WorkerRow> {
        slots
            .iter()
            .filter_map(|slot| {
                let label = worker_label(&slot.name)?;
                if slot.state == StepState::Pending {
                    return None;
                }
                Some(WorkerRow {
                    slot: slot.name.clone(),
                    label: label.to_string(),
                    state: slot.state,
                    attempt: slot.attempt,
                    duration_ms: slot.duration_ms,
                    detail: slot.summary.clone(),
                })
            })
            .collect()
    }

    fn build_gates(slots: &[SlotFacts]) -> Vec<GatePill> {
        let mut gates = Vec::new();
        for name in GATE_SLOTS {
            if let Some(slot) = slots.iter().find(|s| s.name == name) {
                gates.push(GatePill {
                    index: gates.len() + 1,
                    state: slot.state,
                });
            }
        }
        gates
    }

    fn read_progress(proj: &Value) -> ProgressView {
        let Some(prog) = proj.get("progress") else {
            return ProgressView::default();
        };
        let completed = prog
            .get("completed_units")
            .and_then(Value::as_u64)
            .unwrap_or(0) as usize;
        let total = prog.get("total_units").and_then(Value::as_u64).unwrap_or(0) as usize;
        let estimating = prog
            .get("estimating")
            .and_then(Value::as_bool)
            .unwrap_or(total == 0);
        let percent = prog.get("percent").and_then(Value::as_f64).or_else(|| {
            if total > 0 && !estimating {
                Some(completed as f64 / total as f64 * 100.0)
            } else {
                None
            }
        });
        ProgressView {
            completed,
            total,
            percent,
            estimating,
        }
    }

    fn read_cost(proj: &Value) -> CostView {
        let Some(cost) = proj.get("cost") else {
            return CostView::default();
        };
        CostView {
            status: text(cost.get("status")).unwrap_or_else(|| "pending".to_string()),
            total_usd: cost.get("total_cost_usd").and_then(Value::as_f64),
            budget_usd: cost.get("budget_usd").and_then(Value::as_f64),
            input_tokens: cost
                .get("input_tokens")
                .and_then(Value::as_u64)
                .unwrap_or(0),
            output_tokens: cost
                .get("output_tokens")
                .and_then(Value::as_u64)
                .unwrap_or(0),
            settled_calls: cost
                .get("settled_calls")
                .and_then(Value::as_u64)
                .unwrap_or(0),
            unpriced_calls: cost
                .get("unpriced_calls")
                .and_then(Value::as_u64)
                .unwrap_or(0),
        }
    }

    fn read_error(proj: &Value) -> Option<ErrorView> {
        let err = proj.get("error")?;
        if err.is_null() {
            return None;
        }
        Some(ErrorView {
            code: text(err.get("code"))
                .or_else(|| text(err.get("error_code")))
                .unwrap_or_else(|| "ERROR".to_string()),
            message: text(err.get("message")).unwrap_or_else(|| "Execution failed".to_string()),
            suggested_action: text(err.get("suggested_action")),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn projection() -> Value {
        json!({
            "run_id": "run-abc",
            "seq": 7,
            "status": "failed",
            "active_slot": null,
            "audit_verified": true,
            "cost": { "status": "pending", "total_cost_usd": null, "budget_usd": null },
            "progress": {
                "completed_units": 2, "total_units": 11,
                "percent": 18.18, "estimating": false
            },
            "error": {
                "code": "MODEL_AUTH_FAILED",
                "message": "no model provider API key is configured",
                "suggested_action": "Verify the provider API key."
            },
            "slots": [
                { "name": "recon", "status": "completed", "duration_ms": 16870, "attempt": 1 },
                { "name": "blast", "status": "completed", "duration_ms": 2123, "attempt": 1 },
                { "name": "analyst", "status": "failed", "duration_ms": 2, "attempt": 1,
                  "error_code": "MODEL_AUTH_FAILED" },
                { "name": "tester", "status": "pending", "attempt": 0 },
                { "name": "writer", "status": "pending", "attempt": 0 },
                { "name": "sandbox_verify", "status": "pending", "attempt": 0 },
                { "name": "verifier_correctness", "status": "pending", "attempt": 0 },
                { "name": "verifier_security", "status": "pending", "attempt": 0 },
                { "name": "verifier_contract", "status": "pending", "attempt": 0 },
                { "name": "skill_curator", "status": "pending", "attempt": 0 }
            ]
        })
    }

    fn event(method: &str, params: Value) -> RpcStreamEvent {
        RpcStreamEvent::from_notification(method.to_string(), params)
    }

    #[test]
    fn groups_real_slots_without_inventing_stages() {
        let mut state = InlineState::default();
        state.apply_projection(&projection());
        let keys: Vec<&str> = state.stages.iter().map(|s| s.key.as_str()).collect();
        assert_eq!(keys, vec!["recon", "blast", "plan", "swarm", "output"]);
        assert_eq!(state.stages[0].state, StepState::Done);
        assert_eq!(state.stages[0].duration_ms, Some(16870));
        assert_eq!(state.stages[2].state, StepState::Failed);
        assert_eq!(state.stages[3].state, StepState::Pending);
    }

    #[test]
    fn gate_count_comes_from_projection() {
        let mut state = InlineState::default();
        state.apply_projection(&projection());
        assert_eq!(state.gates.len(), 4);
        assert_eq!(state.gates[0].index, 1);
        assert!(state.gates.iter().all(|g| g.state == StepState::Pending));
    }

    #[test]
    fn pending_cost_is_not_zero() {
        let mut state = InlineState::default();
        state.apply_projection(&projection());
        assert_eq!(state.cost.status, "pending");
        assert_eq!(state.cost.total_usd, None);
    }

    #[test]
    fn terminal_error_is_surfaced() {
        let mut state = InlineState::default();
        state.apply_projection(&projection());
        assert!(state.terminal);
        assert!(state.sealed);
        assert_eq!(state.error.as_ref().unwrap().code, "MODEL_AUTH_FAILED");
        assert!(!state.is_busy());
    }

    #[test]
    fn foreign_run_projection_is_ignored() {
        let mut state = InlineState::default();
        state.apply_projection(&projection());
        let foreign = event(
            "event.projection",
            json!({ "run_id": "run-other", "projection": { "run_id": "run-other", "seq": 99,
                    "status": "completed", "slots": [] } }),
        );
        state.apply(&foreign);
        assert_eq!(state.run_id.as_deref(), Some("run-abc"));
        assert_eq!(state.seq, 7);
    }

    #[test]
    fn stale_sequence_is_ignored() {
        let mut state = InlineState::default();
        state.apply_projection(&projection());
        let mut stale = projection();
        stale["seq"] = json!(3);
        stale["status"] = json!("running");
        state.apply_projection(&stale);
        assert_eq!(state.seq, 7);
        assert_eq!(state.status, "failed");
    }

    #[test]
    fn interrupt_flush_sets_terminal_state() {
        let mut state = InlineState::default();
        state.apply_projection(&projection());
        state.apply(&event(
            "event.interrupt",
            json!({ "run_id": "run-abc", "interrupt": {
                "interrupt_id": "intr-1", "kind": "risk_gate",
                "prompt": "Approve high-blast patch?" } }),
        ));
        assert_eq!(state.status, "interrupted");
        assert!(state.terminal);
        assert_eq!(state.interrupt.as_ref().unwrap().interrupt_id, "intr-1");
    }

    #[test]
    fn estimating_progress_has_no_percent() {
        let mut state = InlineState::default();
        state.apply_projection(&json!({
            "run_id": "run-x", "seq": 1, "status": "running",
            "progress": { "completed_units": 0, "total_units": 0, "estimating": true },
            "slots": []
        }));
        assert_eq!(state.progress.percent, None);
        assert!(state.progress.estimating);
    }

    #[test]
    fn unpriced_call_counts_and_tokens_are_read() {
        let mut state = InlineState::default();
        state.apply_projection(&json!({
            "run_id": "run-local", "seq": 4, "status": "completed",
            "cost": {
                "status": "pending", "total_cost_usd": null,
                "input_tokens": 500, "output_tokens": 120,
                "settled_calls": 0, "unpriced_calls": 2
            },
            "slots": []
        }));
        assert_eq!(state.cost.unpriced_calls, 2);
        assert_eq!(state.cost.settled_calls, 0);
        assert_eq!(state.cost.total_tokens(), 620);
        assert_eq!(state.cost.total_usd, None);
    }
}
