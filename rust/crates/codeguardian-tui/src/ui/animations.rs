//! GPU-style terminal shader orchestration powered by `tachyonfx`.
//!
//! Encapsulates `tachyonfx::EffectManager` and all seven semantic transitions
//! (`boot_coalesce`, `swarm_fanout_sweep`, `tab_transition`, `modal_focus_dim`,
//! `slot_rollback_sweep`, `retry_spark`, `audit_chain_seal`). Every shader
//! derives its colors dynamically from `&Theme` and cleanly bypasses all
//! effects when `--no-animations` or `CI=true` is active.

use std::time::Duration as StdDuration;

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use tachyonfx::{fx, Duration, Effect, EffectManager, EffectTimer, Interpolation, Motion};

use crate::app::AnimationTrigger;
use crate::ui::layout::{centered_modal_rect, compute_workspace_layout};
use crate::ui::theme::Theme;

/// Stateful animation coordinator owned by the main render loop.
pub struct AnimationEngine {
    enabled: bool,
    manager: EffectManager<()>,
    last_area: Rect,
}

impl AnimationEngine {
    /// Create a new `AnimationEngine`. When `enabled` is false, all shaders are no-ops.
    pub fn new(enabled: bool) -> Self {
        Self {
            enabled,
            manager: EffectManager::default(),
            last_area: Rect::default(),
        }
    }

    /// Return whether animations are currently enabled.
    // Reserved accessor for the deferred TUI status surface; the
    // render loop reads `enabled` directly today.
    #[allow(dead_code)]
    pub fn is_enabled(&self) -> bool {
        self.enabled
    }

    /// Compile and register the `tachyonfx` shader corresponding to `trigger`.
    pub fn enqueue(&mut self, trigger: AnimationTrigger, theme: &Theme) {
        if !self.enabled {
            return;
        }

        let area = self.last_area;
        let effect = match trigger {
            AnimationTrigger::BootCoalesce => boot_coalesce(theme),
            AnimationTrigger::SwarmFanoutSweep { .. } => swarm_fanout_sweep(theme, area),
            AnimationTrigger::TabTransition { .. } => tab_transition(theme, area),
            AnimationTrigger::ModalFocusDim { opening } => modal_focus_dim(theme, opening, area),
            AnimationTrigger::SlotRollbackSweep { .. } => slot_rollback_sweep(theme, area),
            AnimationTrigger::RetrySpark { .. } => retry_spark(theme, area),
            AnimationTrigger::AuditChainSeal { valid } => audit_chain_seal(theme, valid, area),
        };
        self.manager.add_effect(effect);
    }

    /// Execute active shader pipelines across the rendered frame buffer.
    pub fn process(&mut self, elapsed: StdDuration, buf: &mut Buffer, area: Rect) {
        self.last_area = area;
        if !self.enabled {
            return;
        }
        let fx_duration = to_fx_duration(elapsed);
        self.manager.process_effects(fx_duration, buf, area);
    }
}

/// 1. Boot coalesce: smooth materialization across the workspace.
pub fn boot_coalesce(_theme: &Theme) -> Effect {
    let timer = EffectTimer::from_ms(340, Interpolation::CubicOut);
    fx::coalesce(timer)
}

/// 2. Swarm fan-out sweep: left-to-right pastel accent sweep across the left swarm rail.
pub fn swarm_fanout_sweep(theme: &Theme, area: Rect) -> Effect {
    let timer = EffectTimer::from_ms(280, Interpolation::QuadOut);
    let sweep = fx::sweep_in(Motion::LeftToRight, 12, 0, theme.accent_secondary, timer);
    apply_sub_area(sweep, area, |root| {
        compute_workspace_layout(root).swarm_roster
    })
}

/// 3. Tab transition: crisp horizontal sweep across the right-hand inspector viewport.
pub fn tab_transition(theme: &Theme, area: Rect) -> Effect {
    let timer = EffectTimer::from_ms(210, Interpolation::CubicOut);
    let effect = fx::sweep_in(Motion::LeftToRight, 10, 0, theme.bg_canvas, timer);
    apply_sub_area(effect, area, |root| {
        compute_workspace_layout(root).right_inspector
    })
}

/// 4. Modal focus dim: subtle contrast focus pulse around the centered modal overlay.
pub fn modal_focus_dim(theme: &Theme, opening: bool, area: Rect) -> Effect {
    let timer = EffectTimer::from_ms(190, Interpolation::QuadOut);
    let start_color = if opening {
        theme.bg_canvas
    } else {
        theme.bg_elevated
    };
    let effect = fx::fade_from_fg(start_color, timer);
    apply_sub_area(effect, area, centered_modal_rect)
}

/// 5. Slot rollback sweep: right-to-left alert sweep across the swarm roster on cancellation.
pub fn slot_rollback_sweep(theme: &Theme, area: Rect) -> Effect {
    let timer = EffectTimer::from_ms(300, Interpolation::QuadInOut);
    let effect = fx::sweep_in(Motion::RightToLeft, 10, 0, theme.status_fail, timer);
    apply_sub_area(effect, area, |root| {
        compute_workspace_layout(root).swarm_roster
    })
}

/// 6. Retry spark: energetic pastel-primary flash when a slot starts a retry attempt.
pub fn retry_spark(theme: &Theme, area: Rect) -> Effect {
    let timer = EffectTimer::from_ms(260, Interpolation::BounceOut);
    let effect = fx::fade_from(theme.accent_primary, theme.bg_hover, timer);
    apply_sub_area(effect, area, |root| {
        compute_workspace_layout(root).swarm_roster
    })
}

/// 7. Audit chain seal: left-to-right verification sweep across the bottom-left integrity card.
pub fn audit_chain_seal(theme: &Theme, valid: bool, area: Rect) -> Effect {
    let seal_color = if valid {
        theme.status_pass
    } else {
        theme.status_fail
    };
    let timer = EffectTimer::from_ms(320, Interpolation::CubicOut);
    let effect = fx::sweep_in(Motion::LeftToRight, 8, 0, seal_color, timer);
    apply_sub_area(effect, area, |root| {
        compute_workspace_layout(root).budget_audit
    })
}

fn apply_sub_area<F>(effect: Effect, root: Rect, selector: F) -> Effect
where
    F: FnOnce(Rect) -> Rect,
{
    if root.width == 0 || root.height == 0 {
        return effect;
    }
    let sub = selector(root);
    if sub.width > 0 && sub.height > 0 {
        effect.with_area(sub)
    } else {
        effect
    }
}

fn to_fx_duration(elapsed: StdDuration) -> Duration {
    let millis = elapsed.as_millis().min(u128::from(u32::MAX)) as u32;
    Duration::from_millis(millis.max(1))
}
