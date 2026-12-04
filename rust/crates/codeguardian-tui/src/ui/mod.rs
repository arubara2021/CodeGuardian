//! Master UI compositor and deterministic headless `TestBackend` frame tests.

pub mod animations;
pub mod layout;
pub mod theme;
pub mod widgets;

use std::time::Duration;

use ratatui::Frame;

use crate::app::{ActiveModal, App, InspectorTab};
use crate::ui::animations::AnimationEngine;
use crate::ui::layout::{centered_modal_rect, compute_workspace_layout};
use crate::ui::theme::Theme;
use crate::ui::widgets::{
    ActivityStreamWidget, BlastRadiusWidget, BudgetAuditCard, DiffViewerWidget, FooterBarWidget,
    HeaderBarWidget, InterruptModalWidget, NewRunModalWidget, RunSwitcherWidget, SwarmTreeWidget,
};

/// Render one complete frame of `codeguardian-tui` and apply active `tachyonfx` shaders.
pub fn render(
    frame: &mut Frame<'_>,
    app: &mut App,
    theme: &Theme,
    fx_engine: &mut AnimationEngine,
    elapsed: Duration,
) {
    let area = frame.area();
    frame.render_widget(
        ratatui::widgets::Block::default().style(theme.canvas_style()),
        area,
    );

    let layout = compute_workspace_layout(area);
    HeaderBarWidget::render(frame, layout.header, app, theme);
    SwarmTreeWidget::render(frame, layout.swarm_roster, app, theme);
    BudgetAuditCard::render(frame, layout.budget_audit, app, theme);

    match app.active_tab {
        InspectorTab::Stream => {
            ActivityStreamWidget::render(frame, layout.right_inspector, app, theme)
        }
        InspectorTab::Diff => DiffViewerWidget::render(frame, layout.right_inspector, app, theme),
        InspectorTab::BlastRadius => {
            BlastRadiusWidget::render(frame, layout.right_inspector, app, theme)
        }
    }

    FooterBarWidget::render(frame, layout.footer, app, theme);

    let modal_area = centered_modal_rect(area);
    match app.active_modal {
        ActiveModal::None => {}
        ActiveModal::NewRun => NewRunModalWidget::render(frame, modal_area, app, theme),
        ActiveModal::RunSwitcher => RunSwitcherWidget::render(frame, modal_area, app, theme),
        ActiveModal::Interrupt => InterruptModalWidget::render(frame, modal_area, app, theme),
    }

    fx_engine.process(elapsed, frame.buffer_mut(), area);
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use ratatui::backend::TestBackend;
    use ratatui::Terminal;
    use serde_json::json;

    use super::*;
    use crate::rpc_client::{
        ActivityEvent, CostProjection, PendingInterrupt, ProgressProjection, RunProjection,
        SlotProjection,
    };

    fn buffer_text(terminal: &Terminal<TestBackend>) -> String {
        let buf = terminal.backend().buffer();
        let mut out = String::new();
        for y in 0..buf.area.height {
            for x in 0..buf.area.width {
                out.push_str(buf[(x, y)].symbol());
            }
            out.push('\n');
        }
        out
    }

    #[test]
    fn renders_empty_state_with_new_run_hint() {
        let backend = TestBackend::new(120, 32);
        let mut terminal = Terminal::new(backend).expect("test backend");
        let mut app = App::new(None, None);
        let theme = Theme::default();
        let mut fx = AnimationEngine::new(false);

        terminal
            .draw(|f| render(f, &mut app, &theme, &mut fx, Duration::from_millis(16)))
            .expect("draw frame");

        let rendered = buffer_text(&terminal);
        assert!(rendered.contains("CODEGUARDIAN"));
        assert!(rendered.contains("No active run attached."));
        assert!(rendered.contains("Press [n] to start a new run"));
    }

    #[test]
    fn renders_grouped_swarm_roster_and_diff_tab() {
        let backend = TestBackend::new(132, 36);
        let mut terminal = Terminal::new(backend).expect("test backend");
        let mut app = App::new(Some("run-42".to_string()), None);
        app.apply_projection(RunProjection {
            run_id: "run-42".to_string(),
            seq: 5,
            status: "running".to_string(),
            active_slot: Some("patch_gen".to_string()),
            slots: vec![
                SlotProjection {
                    name: "security_scan".to_string(),
                    group: "parallel_audit".to_string(),
                    status: "completed".to_string(),
                    attempt: 1,
                    duration_ms: Some(1420),
                    ..Default::default()
                },
                SlotProjection {
                    name: "patch_gen".to_string(),
                    group: "remediation".to_string(),
                    status: "running".to_string(),
                    attempt: 2,
                    ..Default::default()
                },
            ],
            cost: CostProjection {
                status: "active".to_string(),
                total_cost_usd: Some(0.1234),
                budget_ceiling_usd: Some(2.0),
                total_input_tokens: 4200,
                total_output_tokens: 950,
                ..Default::default()
            },
            progress: ProgressProjection {
                completed_units: 1,
                total_units: 2,
                percent: Some(50.0),
                ..Default::default()
            },
            diff: Some(
                "--- a/src/lib.rs\n+++ b/src/lib.rs\n@@ -1,2 +1,2 @@\n-old\n+new\n".to_string(),
            ),
            blast_radius: Some(json!({
                "band": "review",
                "risk_score": 0.42,
                "direct_callers": ["api::handler"],
                "transitive_callers": [],
                "contracts": ["must_preserve_auth"]
            })),
            ..Default::default()
        });
        app.record_activity(ActivityEvent {
            event_id: 1,
            run_id: "run-42".to_string(),
            slot: "patch_gen".to_string(),
            kind: "tool_call".to_string(),
            message: "Synthesizing candidate patch".to_string(),
            ..Default::default()
        });

        let theme = Theme::default();
        let mut fx = AnimationEngine::new(false);

        terminal
            .draw(|f| render(f, &mut app, &theme, &mut fx, Duration::from_millis(16)))
            .expect("draw stream tab");
        let stream_frame = buffer_text(&terminal);
        assert!(stream_frame.contains("WORKING"));
        assert!(stream_frame.contains("COMPLETED"));
        assert!(stream_frame.contains("patch_gen #2"));
        assert!(stream_frame.contains("Synthesizing candidate patch"));

        app.set_tab(InspectorTab::Diff);
        terminal
            .draw(|f| render(f, &mut app, &theme, &mut fx, Duration::from_millis(16)))
            .expect("draw diff tab");
        let diff_frame = buffer_text(&terminal);
        assert!(diff_frame.contains("UNIFIED DIFF"));
        assert!(diff_frame.contains("+++ b/src/lib.rs"));
    }

    #[test]
    fn renders_interrupt_modal_when_pending_interrupt_arrives() {
        let backend = TestBackend::new(120, 32);
        let mut terminal = Terminal::new(backend).expect("test backend");
        let mut app = App::new(Some("run-99".to_string()), None);
        app.apply_projection(RunProjection {
            run_id: "run-99".to_string(),
            seq: 2,
            status: "interrupted".to_string(),
            pending_interrupt: Some(PendingInterrupt {
                interrupt_id: "intr-1".to_string(),
                run_id: "run-99".to_string(),
                kind: "approval".to_string(),
                prompt: "Apply high-blast patch to auth.py?".to_string(),
                options: vec!["approve".to_string(), "reject".to_string()],
                ..Default::default()
            }),
            ..Default::default()
        });

        let theme = Theme::default();
        let mut fx = AnimationEngine::new(false);
        terminal
            .draw(|f| render(f, &mut app, &theme, &mut fx, Duration::from_millis(16)))
            .expect("draw interrupt modal");

        let rendered = buffer_text(&terminal);
        assert!(rendered.contains("HUMAN INPUT REQUIRED"));
        assert!(rendered.contains("Apply high-blast patch to auth.py?"));
        assert_eq!(app.active_modal, ActiveModal::Interrupt);
    }
}
