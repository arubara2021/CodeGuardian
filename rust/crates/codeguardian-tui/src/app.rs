//! Central application state store for the CodeGuardian TUI control plane.
//!
//! Owns the active `RunProjection`, per-slot activity logs, swarm roster
//! selection state, right-pane tab navigation, modal forms (`NewRunModal`,
//! `RunSwitcherModal`, `InterruptModal`), and the animation trigger queue
//! consumed by the 60fps compositor.

use std::collections::{HashMap, VecDeque};

use serde_json::json;
use throbber_widgets_tui::ThrobberState;
use tui_scrollview::ScrollViewState;
use tui_textarea::TextArea;

use crate::rpc_client::{
    ActivityEvent, AuditVerifyResult, RpcClientHandle, RpcCommand, RpcEvent, RunProjection,
    SlotProjection,
};

/// Active inspector tab displayed in the right-hand 68% viewport.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InspectorTab {
    Stream,
    Diff,
    BlastRadius,
}

impl InspectorTab {
    /// Return the human-readable tab title.
    pub fn title(self) -> &'static str {
        match self {
            Self::Stream => "Stream",
            Self::Diff => "Diff",
            Self::BlastRadius => "Blast Radius",
        }
    }

    /// Return the 1-based numeric hotkey assigned to this tab.
    pub fn hotkey(self) -> u8 {
        match self {
            Self::Stream => 1,
            Self::Diff => 2,
            Self::BlastRadius => 3,
        }
    }

    /// Cycle forward across the three inspector tabs.
    pub fn next(self) -> Self {
        match self {
            Self::Stream => Self::Diff,
            Self::Diff => Self::BlastRadius,
            Self::BlastRadius => Self::Stream,
        }
    }

    /// Cycle backward across the three inspector tabs.
    pub fn prev(self) -> Self {
        match self {
            Self::Stream => Self::BlastRadius,
            Self::Diff => Self::Stream,
            Self::BlastRadius => Self::Diff,
        }
    }
}

/// Active modal dialog overlay rendered above the split workspace.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActiveModal {
    None,
    NewRun,
    RunSwitcher,
    Interrupt,
}

/// Focused input field inside the `[n]` New Run modal form.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NewRunField {
    Repo,
    Target,
    Directive,
    Mode,
    Budget,
}

impl NewRunField {
    /// Advance focus to the next form field.
    pub fn next(self) -> Self {
        match self {
            Self::Repo => Self::Target,
            Self::Target => Self::Directive,
            Self::Directive => Self::Mode,
            Self::Mode => Self::Budget,
            Self::Budget => Self::Repo,
        }
    }

    /// Move focus to the previous form field.
    pub fn prev(self) -> Self {
        match self {
            Self::Repo => Self::Budget,
            Self::Target => Self::Repo,
            Self::Directive => Self::Target,
            Self::Mode => Self::Directive,
            Self::Budget => Self::Mode,
        }
    }
}

/// Interactive form state for launching a new run from the TUI (`[n]`).
#[derive(Debug, Clone)]
pub struct NewRunForm {
    pub repo: TextArea<'static>,
    pub target: TextArea<'static>,
    pub directive: TextArea<'static>,
    pub mode: String,
    pub budget_usd: TextArea<'static>,
    pub focused: NewRunField,
    pub validation_error: Option<String>,
}

impl Default for NewRunForm {
    fn default() -> Self {
        let mut repo = TextArea::default();
        repo.set_placeholder_text(".");
        repo.insert_str(".");

        let mut target = TextArea::default();
        target.set_placeholder_text("src/");
        target.insert_str(".");

        let mut directive = TextArea::default();
        directive.set_placeholder_text("Describe the analysis or remediation task...");

        let mut budget_usd = TextArea::default();
        budget_usd.set_placeholder_text("5.00");

        Self {
            repo,
            target,
            directive,
            mode: "legacy".to_string(),
            budget_usd,
            focused: NewRunField::Directive,
            validation_error: None,
        }
    }
}

impl NewRunForm {
    /// Return a mutable reference to the currently focused text input buffer.
    pub fn active_textarea_mut(&mut self) -> Option<&mut TextArea<'static>> {
        match self.focused {
            NewRunField::Repo => Some(&mut self.repo),
            NewRunField::Target => Some(&mut self.target),
            NewRunField::Directive => Some(&mut self.directive),
            NewRunField::Budget => Some(&mut self.budget_usd),
            NewRunField::Mode => None,
        }
    }

    /// Toggle between `legacy` and `greenfield` execution modes.
    pub fn toggle_mode(&mut self) {
        self.mode = if self.mode == "legacy" {
            "greenfield".to_string()
        } else {
            "legacy".to_string()
        };
    }

    /// Extract single-line string contents from a `TextArea`.
    pub fn extract_text(area: &TextArea<'_>) -> String {
        area.lines().join("\n").trim().to_string()
    }
}

/// Interactive human-in-the-loop resolution state for a `PendingInterrupt`.
#[derive(Debug, Clone)]
pub struct InterruptForm {
    pub selected_option_idx: usize,
    pub notes: TextArea<'static>,
    pub editing_notes: bool,
}

impl Default for InterruptForm {
    fn default() -> Self {
        let mut notes = TextArea::default();
        notes.set_placeholder_text("Optional operator guidance or clarification response...");
        Self {
            selected_option_idx: 0,
            notes,
            editing_notes: false,
        }
    }
}

/// Semantic shader transition requests queued for `tachyonfx::EffectManager`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AnimationTrigger {
    BootCoalesce,
    SwarmFanoutSweep { group: String },
    TabTransition { tab: InspectorTab },
    ModalFocusDim { opening: bool },
    SlotRollbackSweep { slot: String },
    RetrySpark { slot: String },
    AuditChainSeal { valid: bool },
}

/// WebSocket connection status displayed in the top telemetry bar.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConnectionState {
    Connecting,
    Connected { ws_url: String },
    Reconnecting { attempt: u32, backoff_ms: u64 },
    Disconnected { reason: String },
}

/// Grouped swarm roster section order matching the architectural layout.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SwarmSection {
    NeedsInput,
    Working,
    Completed,
}

impl SwarmSection {
    /// Return the uppercase section label rendered in the left rail.
    pub fn label(self) -> &'static str {
        match self {
            Self::NeedsInput => "NEEDS INPUT",
            Self::Working => "WORKING",
            Self::Completed => "COMPLETED",
        }
    }
}

/// Selectable item inside the grouped swarm roster.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SwarmListItem {
    pub section: SwarmSection,
    pub slot_name: String,
    pub group: String,
    pub status: String,
    pub attempt: u32,
    pub duration_ms: Option<u64>,
    pub summary: Option<String>,
    pub is_parallel_child: bool,
    pub is_last_in_group: bool,
}

/// Root state container for the CodeGuardian terminal interface.
pub struct App {
    pub should_quit: bool,
    pub connection: ConnectionState,
    pub daemon_pid: Option<u32>,
    pub daemon_version: Option<String>,
    pub active_run_id: Option<String>,
    pub projection: Option<RunProjection>,
    pub available_runs: Vec<RunProjection>,
    pub global_events: Vec<ActivityEvent>,
    pub slot_events: HashMap<String, Vec<ActivityEvent>>,
    pub selected_slot_index: usize,
    pub active_tab: InspectorTab,
    pub active_modal: ActiveModal,
    pub new_run_form: NewRunForm,
    pub switcher_selected_index: usize,
    pub interrupt_form: InterruptForm,
    pub stream_scroll: ScrollViewState,
    pub diff_scroll: ScrollViewState,
    pub blast_scroll: ScrollViewState,
    pub throbber_state: ThrobberState,
    pub audit_status: Option<AuditVerifyResult>,
    pub status_banner: Option<(String, bool)>,
    pub pending_animations: VecDeque<AnimationTrigger>,
    pub tick_count: u64,
    rpc_handle: Option<RpcClientHandle>,
}

impl App {
    /// Construct an empty `App` ready to attach to `RpcClientHandle`.
    pub fn new(initial_run_id: Option<String>, rpc_handle: Option<RpcClientHandle>) -> Self {
        let mut pending_animations = VecDeque::new();
        pending_animations.push_back(AnimationTrigger::BootCoalesce);

        Self {
            should_quit: false,
            connection: ConnectionState::Connecting,
            daemon_pid: None,
            daemon_version: None,
            active_run_id: initial_run_id,
            projection: None,
            available_runs: Vec::new(),
            global_events: Vec::new(),
            slot_events: HashMap::new(),
            selected_slot_index: 0,
            active_tab: InspectorTab::Stream,
            active_modal: ActiveModal::None,
            new_run_form: NewRunForm::default(),
            switcher_selected_index: 0,
            interrupt_form: InterruptForm::default(),
            stream_scroll: ScrollViewState::default(),
            diff_scroll: ScrollViewState::default(),
            blast_scroll: ScrollViewState::default(),
            throbber_state: ThrobberState::default(),
            audit_status: None,
            status_banner: None,
            pending_animations,
            tick_count: 0,
            rpc_handle,
        }
    }

    /// Advance frame counters and animated spinner state on each `16.67ms` tick.
    pub fn on_tick(&mut self) {
        self.tick_count = self.tick_count.wrapping_add(1);
        if self.tick_count % 6 == 0 {
            self.throbber_state.calc_next();
        }
    }

    /// Drain all queued shader transitions for the current frame.
    pub fn drain_animations(&mut self) -> Vec<AnimationTrigger> {
        self.pending_animations.drain(..).collect()
    }

    /// Queue an animation trigger if not already at the back of the queue.
    pub fn push_animation(&mut self, trigger: AnimationTrigger) {
        if self.pending_animations.back() != Some(&trigger) {
            self.pending_animations.push_back(trigger);
        }
    }

    /// Apply an inbound `RpcEvent` emitted by the background WebSocket client.
    pub fn apply_rpc_event(&mut self, event: RpcEvent) {
        match event {
            RpcEvent::Connected { ws_url } => {
                self.connection = ConnectionState::Connected { ws_url };
                self.status_banner = None;
            }
            RpcEvent::Disconnected { reason } => {
                self.connection = ConnectionState::Disconnected { reason };
            }
            RpcEvent::Reconnecting {
                attempt,
                backoff_ms,
            } => {
                self.connection = ConnectionState::Reconnecting {
                    attempt,
                    backoff_ms,
                };
            }
            RpcEvent::DaemonStatus {
                pid,
                version,
                active_runs,
            } => {
                self.daemon_pid = Some(pid);
                self.daemon_version = Some(version);
                if self.active_run_id.is_none() {
                    if let Some(first_active) = active_runs.first() {
                        self.select_and_subscribe_run(first_active.clone());
                    }
                }
            }
            RpcEvent::RunStarted { run_id, projection } => {
                self.global_events.clear();
                self.slot_events.clear();
                self.active_run_id = Some(run_id.clone());
                self.apply_projection(projection);
                self.send_rpc(RpcCommand::SubscribeRun {
                    run_id,
                    last_seq: None,
                    since_event_id: None,
                });
                self.send_rpc(RpcCommand::ListRuns {
                    status: None,
                    limit: 25,
                });
            }
            RpcEvent::RunsListed { runs } => {
                let should_auto_attach = self.active_run_id.is_none();
                let first_candidate = runs.first().map(|r| r.run_id.clone());
                self.available_runs = runs;
                if self.switcher_selected_index >= self.available_runs.len() {
                    self.switcher_selected_index = 0;
                }
                if should_auto_attach {
                    if let Some(run_id) = first_candidate {
                        self.select_and_subscribe_run(run_id);
                    }
                }
            }
            RpcEvent::Subscribed {
                run_id,
                projection,
                events,
            } => {
                self.active_run_id = Some(run_id);
                self.apply_projection(projection);
                for ev in events {
                    self.record_activity(ev);
                }
            }
            RpcEvent::ProjectionUpdated {
                run_id,
                seq: _,
                projection,
            } => {
                if self.active_run_id.as_deref() == Some(run_id.as_str()) {
                    self.apply_projection(projection);
                }
                if let Some(existing) = self.available_runs.iter_mut().find(|r| r.run_id == run_id)
                {
                    if let Some(latest) = &self.projection {
                        if latest.run_id == run_id {
                            *existing = latest.clone();
                        }
                    }
                }
            }
            RpcEvent::ActivityReceived { run_id, event } => {
                if self.active_run_id.as_deref() == Some(run_id.as_str()) {
                    self.record_activity(event);
                }
            }
            RpcEvent::InterruptReceived { run_id, interrupt } => {
                if self.active_run_id.as_deref() == Some(run_id.as_str()) {
                    if let Some(proj) = self.projection.as_mut() {
                        proj.pending_interrupt = Some(interrupt);
                        proj.status = "interrupted".to_string();
                    }
                    self.open_interrupt_modal();
                }
            }
            RpcEvent::InterruptResolved {
                run_id,
                interrupt_id: _,
            } => {
                if self.active_run_id.as_deref() == Some(run_id.as_str()) {
                    if let Some(proj) = self.projection.as_mut() {
                        proj.pending_interrupt = None;
                    }
                    if self.active_modal == ActiveModal::Interrupt {
                        self.close_modal();
                    }
                }
            }
            RpcEvent::AuditVerified { result } => {
                let valid = result.valid;
                self.audit_status = Some(result);
                self.push_animation(AnimationTrigger::AuditChainSeal { valid });
                self.status_banner = Some((
                    if valid {
                        "Audit SHA-256 chain verified".to_string()
                    } else {
                        "Audit chain verification failed".to_string()
                    },
                    !valid,
                ));
            }
            RpcEvent::ActionAcknowledged { method, payload: _ } => {
                self.status_banner = Some((format!("Executed {}", method), false));
            }
            RpcEvent::RpcError {
                method,
                code,
                message,
                suggested_action,
                recoverable: _,
            } => {
                let prefix = method.unwrap_or_else(|| "rpc".to_string());
                let detail = match suggested_action {
                    Some(hint) => format!("{} ({}): {} — {}", prefix, code, message, hint),
                    None => format!("{} ({}): {}", prefix, code, message),
                };
                self.status_banner = Some((detail, true));
            }
        }
    }

    /// Merge a new `RunProjection` snapshot and emit semantic animation triggers.
    pub fn apply_projection(&mut self, incoming: RunProjection) {
        let prev_slots: HashMap<String, SlotProjection> = self
            .projection
            .as_ref()
            .map(|p| {
                p.slots
                    .iter()
                    .map(|s| (s.name.clone(), s.clone()))
                    .collect()
            })
            .unwrap_or_default();

        let mut newly_running_groups: Vec<String> = Vec::new();
        for slot in &incoming.slots {
            match prev_slots.get(&slot.name) {
                Some(prev) => {
                    if prev.status != "running"
                        && slot.status == "running"
                        && !slot.group.is_empty()
                        && !newly_running_groups.contains(&slot.group)
                    {
                        newly_running_groups.push(slot.group.clone());
                    }
                    if prev.status != "cancelled" && slot.status == "cancelled" {
                        self.push_animation(AnimationTrigger::SlotRollbackSweep {
                            slot: slot.name.clone(),
                        });
                    }
                    if slot.attempt > prev.attempt {
                        self.push_animation(AnimationTrigger::RetrySpark {
                            slot: slot.name.clone(),
                        });
                    }
                }
                None => {
                    if slot.status == "running"
                        && !slot.group.is_empty()
                        && !newly_running_groups.contains(&slot.group)
                    {
                        newly_running_groups.push(slot.group.clone());
                    }
                }
            }
        }

        for group in newly_running_groups {
            let group_count = incoming
                .slots
                .iter()
                .filter(|s| s.group == group && s.status == "running")
                .count();
            if group_count > 1 {
                self.push_animation(AnimationTrigger::SwarmFanoutSweep { group });
            }
        }

        let has_interrupt = incoming.pending_interrupt.is_some();
        self.projection = Some(incoming);

        let roster_len = self.grouped_swarm_items().len();
        if roster_len == 0 {
            self.selected_slot_index = 0;
        } else if self.selected_slot_index >= roster_len {
            self.selected_slot_index = roster_len - 1;
        }

        if has_interrupt && self.active_modal == ActiveModal::None {
            self.open_interrupt_modal();
        }
    }

    /// Record an `ActivityEvent` into both the global timeline and its slot bucket.
    pub fn record_activity(&mut self, event: ActivityEvent) {
        if self
            .global_events
            .iter()
            .any(|existing| existing.event_id != 0 && existing.event_id == event.event_id)
        {
            return;
        }
        let slot_key = if event.slot.is_empty() {
            "system".to_string()
        } else {
            event.slot.clone()
        };
        self.slot_events
            .entry(slot_key)
            .or_default()
            .push(event.clone());
        self.global_events.push(event);
    }

    /// Build the ordered swarm roster grouped into `NEEDS INPUT`, `WORKING`, and `COMPLETED`.
    pub fn grouped_swarm_items(&self) -> Vec<SwarmListItem> {
        let Some(proj) = &self.projection else {
            return Vec::new();
        };

        let interrupt_slot = proj
            .pending_interrupt
            .as_ref()
            .and_then(|i| i.slot.as_deref());

        let mut needs_input = Vec::new();
        let mut working = Vec::new();
        let mut completed = Vec::new();

        for slot in &proj.slots {
            let is_interrupted =
                slot.status == "interrupted" || interrupt_slot == Some(slot.name.as_str());
            if is_interrupted {
                needs_input.push(slot);
            } else if matches!(slot.status.as_str(), "running" | "pending") {
                working.push(slot);
            } else {
                completed.push(slot);
            }
        }

        let mut items = Vec::with_capacity(proj.slots.len());
        append_section_items(&mut items, SwarmSection::NeedsInput, &needs_input);
        append_section_items(&mut items, SwarmSection::Working, &working);
        append_section_items(&mut items, SwarmSection::Completed, &completed);
        items
    }

    /// Return the currently highlighted swarm slot item, if any.
    pub fn selected_swarm_item(&self) -> Option<SwarmListItem> {
        self.grouped_swarm_items()
            .into_iter()
            .nth(self.selected_slot_index)
    }

    /// Return the full `SlotProjection` for the currently highlighted swarm node.
    pub fn selected_slot_projection(&self) -> Option<&SlotProjection> {
        let selected = self.selected_swarm_item()?;
        let proj = self.projection.as_ref()?;
        proj.slots.iter().find(|s| s.name == selected.slot_name)
    }

    /// Return filtered activity events scoped to the selected slot (or all events if none match).
    pub fn active_slot_events(&self) -> &[ActivityEvent] {
        if let Some(selected) = self.selected_swarm_item() {
            if let Some(events) = self.slot_events.get(&selected.slot_name) {
                if !events.is_empty() {
                    return events.as_slice();
                }
            }
        }
        self.global_events.as_slice()
    }

    /// Move selection up in the swarm roster.
    pub fn select_prev_slot(&mut self) {
        let count = self.grouped_swarm_items().len();
        if count == 0 {
            return;
        }
        if self.selected_slot_index == 0 {
            self.selected_slot_index = count - 1;
        } else {
            self.selected_slot_index -= 1;
        }
        self.stream_scroll = ScrollViewState::default();
    }

    /// Move selection down in the swarm roster.
    pub fn select_next_slot(&mut self) {
        let count = self.grouped_swarm_items().len();
        if count == 0 {
            return;
        }
        self.selected_slot_index = (self.selected_slot_index + 1) % count;
        self.stream_scroll = ScrollViewState::default();
    }

    /// Switch the right-hand inspector tab and trigger a transition shader.
    pub fn set_tab(&mut self, tab: InspectorTab) {
        if self.active_tab != tab {
            self.active_tab = tab;
            self.push_animation(AnimationTrigger::TabTransition { tab });
        }
    }

    /// Open the `[n]` New Run modal overlay.
    pub fn open_new_run_modal(&mut self) {
        self.new_run_form = NewRunForm::default();
        self.active_modal = ActiveModal::NewRun;
        self.push_animation(AnimationTrigger::ModalFocusDim { opening: true });
    }

    /// Open the `[l]` Run Switcher modal and refresh the run list from the daemon.
    pub fn open_run_switcher(&mut self) {
        self.active_modal = ActiveModal::RunSwitcher;
        self.push_animation(AnimationTrigger::ModalFocusDim { opening: true });
        self.send_rpc(RpcCommand::ListRuns {
            status: None,
            limit: 25,
        });
    }

    /// Open the inline/modal interrupt approval prompt when a `PendingInterrupt` is active.
    pub fn open_interrupt_modal(&mut self) {
        let has_interrupt = self
            .projection
            .as_ref()
            .and_then(|p| p.pending_interrupt.as_ref())
            .is_some();
        if !has_interrupt {
            self.status_banner =
                Some(("No pending interrupt on the active run".to_string(), false));
            return;
        }
        self.interrupt_form = InterruptForm::default();
        self.active_modal = ActiveModal::Interrupt;
        self.push_animation(AnimationTrigger::ModalFocusDim { opening: true });
    }

    /// Close any open modal overlay.
    pub fn close_modal(&mut self) {
        if self.active_modal != ActiveModal::None {
            self.active_modal = ActiveModal::None;
            self.push_animation(AnimationTrigger::ModalFocusDim { opening: false });
        }
    }

    /// Submit the `[n]` New Run modal form to the daemon via `run.start`.
    pub fn submit_new_run(&mut self) {
        let repo = NewRunForm::extract_text(&self.new_run_form.repo);
        let target = NewRunForm::extract_text(&self.new_run_form.target);
        let directive = NewRunForm::extract_text(&self.new_run_form.directive);
        let budget_raw = NewRunForm::extract_text(&self.new_run_form.budget_usd);

        if directive.is_empty() {
            self.new_run_form.validation_error =
                Some("Directive is required before starting a run.".to_string());
            return;
        }

        let budget_usd = if budget_raw.is_empty() {
            None
        } else {
            match budget_raw.parse::<f64>() {
                Ok(val) if val > 0.0 => Some(val),
                _ => {
                    self.new_run_form.validation_error =
                        Some("Budget must be a positive USD number.".to_string());
                    return;
                }
            }
        };

        let resolved_repo = if repo.is_empty() {
            ".".to_string()
        } else {
            repo
        };
        let resolved_target = if target.is_empty() {
            ".".to_string()
        } else {
            target
        };

        self.new_run_form.validation_error = None;
        self.send_rpc(RpcCommand::StartRun {
            repo: resolved_repo,
            target: resolved_target,
            directive,
            band_override: None,
            budget_usd,
            mode: self.new_run_form.mode.clone(),
            verify: true,
            apply: false,
        });
        self.close_modal();
    }

    /// Attach the TUI to `run_id` and subscribe to live projection and activity updates.
    pub fn select_and_subscribe_run(&mut self, run_id: String) {
        if let Some(prev_id) = self.active_run_id.take() {
            if prev_id != run_id {
                self.send_rpc(RpcCommand::UnsubscribeRun { run_id: prev_id });
            }
        }
        self.global_events.clear();
        self.slot_events.clear();
        self.selected_slot_index = 0;
        self.active_run_id = Some(run_id.clone());
        self.send_rpc(RpcCommand::SubscribeRun {
            run_id,
            last_seq: None,
            since_event_id: None,
        });
    }

    /// Confirm the highlighted run inside the `[l]` Run Switcher modal.
    pub fn confirm_run_switcher_selection(&mut self) {
        let Some(chosen) = self
            .available_runs
            .get(self.switcher_selected_index)
            .cloned()
        else {
            self.close_modal();
            return;
        };
        let target_id = chosen.run_id.clone();
        self.apply_projection(chosen);
        self.select_and_subscribe_run(target_id);
        self.close_modal();
    }

    /// Cancel the currently selected swarm slot (`[c]`).
    pub fn cancel_selected_slot(&mut self) {
        let Some(run_id) = self.active_run_id.clone() else {
            return;
        };
        let Some(selected) = self.selected_swarm_item() else {
            return;
        };
        self.send_rpc(RpcCommand::CancelSlot {
            run_id,
            slot: selected.slot_name,
            reason: Some("Operator cancelled slot from TUI".to_string()),
        });
    }

    /// Cancel all active slots sharing the selected slot's parallel phase group (`[C]`).
    pub fn cancel_selected_group(&mut self) {
        let Some(run_id) = self.active_run_id.clone() else {
            return;
        };
        let Some(selected) = self.selected_swarm_item() else {
            return;
        };
        if selected.group.is_empty() {
            self.cancel_selected_slot();
            return;
        }
        self.send_rpc(RpcCommand::CancelGroup {
            run_id,
            group: selected.group,
            reason: Some("Operator cancelled phase group from TUI".to_string()),
        });
    }

    /// Retry the currently selected slot (`[r]` for `clean_slate`, `[R]` for `prior_attempt`).
    pub fn retry_selected_slot(&mut self, include_prior_attempt: bool) {
        let Some(run_id) = self.active_run_id.clone() else {
            return;
        };
        let Some(selected) = self.selected_swarm_item() else {
            return;
        };
        let mode = if include_prior_attempt {
            "prior_attempt"
        } else {
            "clean_slate"
        };
        self.send_rpc(RpcCommand::RetryCheckpoint {
            run_id,
            checkpoint_id: format!("latest:{}", selected.slot_name),
            slot: selected.slot_name,
            mode: mode.to_string(),
            feedback: None,
        });
    }

    /// Toggle pause/resume on the active run (`[p]`).
    pub fn toggle_pause_active_run(&mut self) {
        let Some(run_id) = self.active_run_id.clone() else {
            return;
        };
        let is_paused = self
            .projection
            .as_ref()
            .map(|p| p.status == "paused")
            .unwrap_or(false);
        if is_paused {
            self.send_rpc(RpcCommand::ResumeRun { run_id });
        } else {
            self.send_rpc(RpcCommand::PauseRun {
                run_id,
                reason: Some("Operator paused run from TUI".to_string()),
            });
        }
    }

    /// Request SHA-256 audit chain verification from the daemon (`[a]`).
    pub fn trigger_audit_verify(&mut self) {
        self.send_rpc(RpcCommand::VerifyAudit {
            run_id: self.active_run_id.clone(),
            audit_path: None,
        });
    }

    /// Resolve the active `PendingInterrupt` using the selected option and optional notes.
    pub fn submit_interrupt_resolution(&mut self, explicit_decision: Option<&str>) {
        let Some(run_id) = self.active_run_id.clone() else {
            return;
        };
        let Some(interrupt) = self
            .projection
            .as_ref()
            .and_then(|p| p.pending_interrupt.clone())
        else {
            self.close_modal();
            return;
        };

        let options = if interrupt.options.is_empty() {
            vec!["approve".to_string(), "reject".to_string()]
        } else {
            interrupt.options.clone()
        };

        let decision = explicit_decision
            .map(ToString::to_string)
            .or_else(|| {
                options
                    .get(self.interrupt_form.selected_option_idx)
                    .cloned()
            })
            .unwrap_or_else(|| "approve".to_string());

        let notes = NewRunForm::extract_text(&self.interrupt_form.notes);
        let payload = if notes.is_empty() {
            json!({})
        } else {
            json!({ "notes": notes })
        };

        self.send_rpc(RpcCommand::ResolveInterrupt {
            run_id,
            interrupt_id: interrupt.interrupt_id,
            decision,
            payload,
        });
        self.close_modal();
    }

    /// Send an outbound `RpcCommand` if a daemon handle is connected.
    pub fn send_rpc(&mut self, cmd: RpcCommand) {
        if let Some(handle) = &self.rpc_handle {
            if !handle.send(cmd) {
                self.status_banner = Some((
                    "RPC worker channel closed; restart TUI to reconnect".to_string(),
                    true,
                ));
            }
        }
    }
}

fn append_section_items(
    out: &mut Vec<SwarmListItem>,
    section: SwarmSection,
    slots: &[&SlotProjection],
) {
    let mut group_counts: HashMap<&str, usize> = HashMap::new();
    for slot in slots {
        if !slot.group.is_empty() {
            *group_counts.entry(slot.group.as_str()).or_insert(0) += 1;
        }
    }

    let mut seen_in_group: HashMap<&str, usize> = HashMap::new();
    for slot in slots {
        let total_in_group = if slot.group.is_empty() {
            1
        } else {
            *group_counts.get(slot.group.as_str()).unwrap_or(&1)
        };
        let idx = if slot.group.is_empty() {
            1
        } else {
            let entry = seen_in_group.entry(slot.group.as_str()).or_insert(0);
            *entry += 1;
            *entry
        };

        out.push(SwarmListItem {
            section,
            slot_name: slot.name.clone(),
            group: slot.group.clone(),
            status: slot.status.clone(),
            attempt: slot.attempt,
            duration_ms: slot.duration_ms,
            summary: slot.summary.clone(),
            is_parallel_child: total_in_group > 1,
            is_last_in_group: idx == total_in_group,
        });
    }
}
