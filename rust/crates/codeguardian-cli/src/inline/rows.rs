//! Single-line header, pipeline tree rows, pills, and right-aligned telemetry.
//!
//! Presentation groups come from the reducer; this module only draws them.
//! Payloads the projection does not carry arrive through [`RowExtras`] and
//! stay absent until the caller supplies real values.
//!
//! Stream rows compose to plain text with a transparent background so they sit
//! inside the user's terminal theme instead of painting an obsidian canvas.
//! Noise suppression hides zero-valued payloads (`0.0 PROCEED`, `+0 -0`,
//! `0 crates`) so the tree reads as signal, not inventory. The audit seal is a
//! separate muted line so a green pill never shares a row with a red glyph.

use super::ansi::{self, ColorMode};
use super::diff;
use super::progress;
use super::state::{ErrorView, InterruptView, StageRow, WorkerRow};
use super::{palette, InlineState, StepState};
use crate::theme::Rgb;

const SPINNER: [&str; 10] = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];
/// Display-column budget for the target pill; overlong paths are clipped.
const TARGET_MAX: usize = 28;

/// Resolved drawing parameters for one frame.
#[derive(Debug, Clone, Copy)]
pub struct Style {
    pub mode: ColorMode,
    pub unicode: bool,
    pub width: usize,
    pub phase: usize,
}

impl Style {
    pub fn new(mode: ColorMode, unicode: bool, width: usize, phase: usize) -> Self {
        Self {
            mode,
            unicode,
            width,
            phase,
        }
    }
}

/// Caller-supplied payloads that the projection deliberately excludes.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct RowExtras {
    pub blast_crates: Option<usize>,
    pub blast_chain: Vec<String>,
    pub plan_files: Option<usize>,
    pub plan_added: Option<usize>,
    pub plan_removed: Option<usize>,
}

fn bold(mode: ColorMode) -> &'static str {
    if mode == ColorMode::Plain {
        ""
    } else {
        "\x1b[1m"
    }
}

fn paint(mode: ColorMode, rgb: Rgb, text: &str) -> String {
    format!("{}{}{}", ansi::fg(mode, rgb), text, ansi::reset(mode))
}

fn pill(mode: ColorMode, fg: Rgb, bg: Rgb, text: &str) -> String {
    format!(
        "{}{}{} {} {}",
        ansi::bg(mode, bg),
        ansi::fg(mode, fg),
        bold(mode),
        text,
        ansi::reset(mode)
    )
}

fn first_line(text: &str) -> &str {
    text.lines().next().unwrap_or("").trim()
}

fn format_ms(ms: u64) -> String {
    if ms >= 1000 {
        format!("{:.2}s", ms as f64 / 1000.0)
    } else {
        format!("{ms}ms")
    }
}

/// Abbreviate a token count for a single-line telemetry cell.
fn format_tokens(tokens: u64) -> String {
    if tokens >= 1_000_000 {
        format!("{:.1}M", tokens as f64 / 1_000_000.0)
    } else if tokens >= 1_000 {
        format!("{:.1}k", tokens as f64 / 1_000.0)
    } else {
        tokens.to_string()
    }
}

/// Honest cost telemetry: settled USD, explicit unpriced work, or pending.
///
/// A run whose model calls carry no price is not a $0.00 run. It reports the
/// token volume it actually consumed and says the price is unknown. A
/// terminal run that made no model calls at all reports nothing, because
/// nothing is pending.
fn cost_label(state: &InlineState) -> Option<String> {
    let cost = &state.cost;
    if let Some(usd) = cost.total_usd {
        if cost.unpriced_calls > 0 {
            return Some(format!("${usd:.3} · {} unpriced", cost.unpriced_calls));
        }
        return Some(format!("${usd:.3}"));
    }
    if cost.unpriced_calls > 0 {
        let tokens = cost.total_tokens();
        if tokens > 0 {
            return Some(format!("unpriced · {} tokens", format_tokens(tokens)));
        }
        return Some(format!("unpriced · {} calls", cost.unpriced_calls));
    }
    if cost.settled_calls == 0
        && !state.terminal
        && cost.status == "pending"
        && state.run_id.is_some()
    {
        return Some("cost pending".to_string());
    }
    None
}

fn band_tint(band: &str) -> Rgb {
    match band.trim().to_ascii_lowercase().as_str() {
        "block" => palette::CORAL,
        "review" => palette::AMBER,
        _ => palette::EMERALD,
    }
}

fn connector(is_last: bool, unicode: bool) -> &'static str {
    match (is_last, unicode) {
        (true, true) => "╰── ",
        (true, false) => "\\- ",
        (false, true) => "├── ",
        (false, false) => "|- ",
    }
}

/// Place `right` flush against the right edge, truncating `left` first.
fn with_right(left: String, right: String, width: usize) -> String {
    let rw = ansi::display_width(&right);
    if rw == 0 {
        return ansi::pad_to(&left, width);
    }
    let budget = width.saturating_sub(rw + 2);
    let fitted = ansi::fit(&left, budget);
    let lw = ansi::display_width(&fitted);
    let mut out = fitted;
    out.push_str(&" ".repeat(width.saturating_sub(lw + rw)));
    out.push_str(&right);
    ansi::pad_to(&out, width)
}

/// Glyph and tint for a pipeline or worker step.
pub fn step_glyph(state: StepState, unicode: bool, phase: usize) -> (&'static str, Rgb) {
    match state {
        StepState::Done => (if unicode { "✓" } else { "+" }, palette::EMERALD),
        StepState::Failed => (if unicode { "✗" } else { "x" }, palette::CORAL),
        StepState::Running => (
            if unicode {
                SPINNER[phase % SPINNER.len()]
            } else {
                ">"
            },
            palette::LAVENDER,
        ),
        StepState::Cancelled => (if unicode { "⊘" } else { "-" }, palette::TEXT_MUTED),
        StepState::Skipped => (if unicode { "·" } else { "." }, palette::TEXT_MUTED),
        StepState::Pending => (if unicode { "·" } else { "." }, palette::SLATE),
    }
}

/// Two-column geometric shield: emerald left facet, lavender right.
pub fn shield(mode: ColorMode, unicode: bool) -> String {
    if !unicode {
        return paint(mode, palette::LAVENDER, "/\\");
    }
    format!(
        "{}◤{}{}◥{}",
        ansi::fg(mode, palette::EMERALD),
        ansi::reset(mode),
        ansi::fg(mode, palette::LAVENDER),
        ansi::reset(mode)
    )
}

/// One-row header: emblem and wordmark left, live telemetry right.
///
/// The `sealed` fact is intentionally absent here; it belongs to the trailing
/// seal line so a green pill never sits beside a red failure glyph.
pub fn header(state: &InlineState, style: Style) -> String {
    let mode = style.mode;
    let mut left = shield(mode, style.unicode);
    left.push(' ');
    left.push_str(bold(mode));
    left.push_str(&paint(mode, palette::TEXT, "codeguardian"));
    left.push_str(&paint(
        mode,
        palette::TEXT_MUTED,
        concat!(" v", env!("CARGO_PKG_VERSION")),
    ));

    let mut right: Vec<String> = Vec::new();
    if let Some(ms) = state.context.daemon_latency_ms {
        let dot = if style.unicode { "●" } else { "*" };
        right.push(format!(
            "{} {}",
            paint(mode, palette::SKY, dot),
            paint(mode, palette::SKY, &format!("daemon {ms:.1}ms"))
        ));
    }
    if let Some(posture) = state
        .context
        .posture
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        right.push(pill(
            mode,
            palette::CANVAS,
            palette::AMBER,
            &posture.to_ascii_lowercase(),
        ));
    }

    let join = |segs: &[String]| segs.join("  ");
    let mut joined = join(&right);
    while !right.is_empty()
        && ansi::display_width(&left) + 2 + ansi::display_width(&joined) > style.width
    {
        right.remove(0);
        joined = join(&right);
    }
    let lw = ansi::display_width(&left);
    let rw = ansi::display_width(&joined);
    let mut line = left;
    if rw > 0 && lw + 2 + rw <= style.width {
        line.push_str(&" ".repeat(style.width - lw - rw));
        line.push_str(&joined);
    }
    ansi::pad_to(&line, style.width)
}

/// Hairline slate divider beneath the header.
pub fn divider(style: Style) -> String {
    let glyph = if style.unicode { "─" } else { "-" };
    paint(style.mode, palette::SLATE, &glyph.repeat(style.width))
}

/// Recon payload with noise suppression and target-pill clipping.
fn recon_payload(state: &InlineState, style: Style) -> String {
    let mode = style.mode;
    let mut parts: Vec<String> = Vec::new();
    if let Some(target) = state
        .context
        .target
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        let clipped: String = if target.chars().count() > TARGET_MAX {
            let mut s: String = target.chars().take(TARGET_MAX - 1).collect();
            s.push('…');
            s
        } else {
            target.to_string()
        };
        parts.push(pill(mode, palette::CANVAS, palette::LAVENDER, &clipped));
    }
    let band = state.context.band.as_deref().unwrap_or("proceed");
    let show_band = matches!(
        band.trim().to_ascii_lowercase().as_str(),
        "review" | "block"
    );
    if let Some(score) = state.context.risk_score.filter(|s| *s > 0.0) {
        let tint = band_tint(band);
        parts.push(progress::mini_bar(
            (score / 100.0).clamp(0.0, 1.0),
            8,
            tint,
            mode,
            style.unicode,
        ));
        parts.push(paint(mode, tint, &format!("{score:.1}")));
    }
    if show_band {
        let tint = band_tint(band);
        parts.push(pill(
            mode,
            palette::CANVAS,
            tint,
            &band.to_ascii_uppercase(),
        ));
    }
    parts.join("  ")
}

/// Blast payload with noise suppression.
fn blast_payload(extras: &RowExtras, style: Style) -> String {
    let mode = style.mode;
    let mut parts: Vec<String> = Vec::new();
    if let Some(n) = extras.blast_crates.filter(|n| *n > 0) {
        parts.push(paint(mode, palette::TEXT_DIM, &format!("{n} crates")));
    }
    if !extras.blast_chain.is_empty() {
        let arrow = if style.unicode { " → " } else { " -> " };
        let mut chain = String::new();
        for (idx, node) in extras.blast_chain.iter().enumerate() {
            if idx > 0 {
                chain.push_str(&paint(mode, palette::SLATE, arrow));
            }
            chain.push_str(&paint(mode, palette::SKY, node));
        }
        parts.push(chain);
    }
    parts.join("  ")
}

/// Plan payload with noise suppression (`+0 -0` stays invisible).
fn plan_payload(extras: &RowExtras, style: Style) -> String {
    let mode = style.mode;
    let mut parts: Vec<String> = Vec::new();
    if let Some(n) = extras.plan_files.filter(|n| *n > 0) {
        parts.push(paint(mode, palette::TEXT_DIM, &format!("{n} files")));
    }
    let added = extras.plan_added.unwrap_or(0);
    let removed = extras.plan_removed.unwrap_or(0);
    if added > 0 || removed > 0 {
        if added > 0 {
            parts.push(paint(mode, palette::EMERALD, &format!("+{added}")));
        }
        if removed > 0 {
            parts.push(paint(mode, palette::CORAL, &format!("-{removed}")));
        }
    }
    parts.join("  ")
}

fn swarm_payload(state: &InlineState, style: Style) -> String {
    let workers = state.workers.len();
    if workers == 0 {
        return String::new();
    }
    paint(style.mode, palette::TEXT_DIM, &format!("{workers} workers"))
}

fn stage_payload(
    stage: &StageRow,
    state: &InlineState,
    extras: &RowExtras,
    style: Style,
) -> String {
    match stage.key.as_str() {
        "recon" => recon_payload(state, style),
        "blast" => blast_payload(extras, style),
        "plan" => plan_payload(extras, style),
        "swarm" => swarm_payload(state, style),
        _ => String::new(),
    }
}

/// One pipeline stage row with its tree connector and flush-right timing.
pub fn stage_row(
    stage: &StageRow,
    state: &InlineState,
    extras: &RowExtras,
    is_last: bool,
    style: Style,
) -> String {
    let mode = style.mode;
    let (glyph, tint) = step_glyph(stage.state, style.unicode, style.phase);
    let mut left = paint(mode, palette::SLATE, connector(is_last, style.unicode));
    left.push_str(&paint(mode, tint, glyph));
    left.push(' ');
    left.push_str(bold(mode));
    left.push_str(&paint(mode, palette::TEXT, &stage.label));

    let payload = stage_payload(stage, state, extras, style);
    if !payload.is_empty() {
        left.push_str("  ");
        left.push_str(&payload);
    }

    let mut right: Vec<String> = Vec::new();
    if stage.key == "swarm" {
        if let Some(label) = cost_label(state) {
            let tint = if state.cost.total_usd.is_some() {
                palette::TEXT_DIM
            } else {
                palette::TEXT_MUTED
            };
            right.push(paint(mode, tint, &label));
        }
        if stage.state == StepState::Running {
            right.push(paint(
                mode,
                palette::TEXT_MUTED,
                &format_ms(state.elapsed_ms),
            ));
        }
    }
    if stage.state != StepState::Running {
        if let Some(ms) = stage.duration_ms {
            right.push(paint(mode, palette::TEXT_MUTED, &format_ms(ms)));
        }
    }
    with_right(left, right.join("  "), style.width)
}

fn activity_dots(phase: usize, unicode: bool) -> String {
    if !unicode {
        return ".".repeat((phase % 3) + 1);
    }
    let active = phase % 3;
    (0..3)
        .map(|idx| if idx == active { '●' } else { '·' })
        .collect()
}

/// One concurrent worker branch beneath the swarm row.
pub fn worker_row(worker: &WorkerRow, prefix: &str, is_last: bool, style: Style) -> String {
    let mode = style.mode;
    let (glyph, tint) = step_glyph(worker.state, style.unicode, style.phase);
    let mut left = paint(
        mode,
        palette::SLATE,
        &format!("{prefix}{}", connector(is_last, style.unicode)),
    );
    left.push_str(&paint(mode, tint, glyph));
    left.push(' ');
    left.push_str(bold(mode));
    left.push_str(&paint(mode, palette::TEXT, &worker.label));

    if let Some(detail) = worker.detail.as_deref().filter(|s| !s.trim().is_empty()) {
        let clipped: String = first_line(detail).chars().take(48).collect();
        left.push_str("  ");
        left.push_str(&paint(mode, palette::TEXT_DIM, &clipped));
    }

    let mut right: Vec<String> = Vec::new();
    match worker.state {
        StepState::Done | StepState::Failed => {
            let bar_tint = if worker.state == StepState::Done {
                palette::EMERALD
            } else {
                palette::CORAL
            };
            right.push(progress::mini_bar(1.0, 4, bar_tint, mode, style.unicode));
            if let Some(ms) = worker.duration_ms {
                right.push(paint(mode, palette::TEXT_MUTED, &format_ms(ms)));
            }
        }
        StepState::Running => {
            right.push(paint(
                mode,
                palette::LAVENDER,
                &activity_dots(style.phase, style.unicode),
            ));
            right.push(paint(mode, palette::LAVENDER, "live"));
        }
        _ => {}
    }
    with_right(left, right.join("  "), style.width)
}

/// Structured failure rows: cause plus the engine's suggested action.
pub fn error_rows(err: &ErrorView, prefix: &str, style: Style) -> Vec<String> {
    let mode = style.mode;
    let mark = if style.unicode { "✗" } else { "x" };
    let mut line = paint(mode, palette::SLATE, prefix);
    line.push_str(&paint(
        mode,
        palette::CORAL,
        &format!("{mark} {}", err.code),
    ));
    line.push(' ');
    line.push_str(&paint(mode, palette::TEXT_DIM, first_line(&err.message)));
    let mut out = vec![ansi::pad_to(&ansi::fit(&line, style.width), style.width)];
    if let Some(action) = err
        .suggested_action
        .as_deref()
        .filter(|s| !s.trim().is_empty())
    {
        let arrow = if style.unicode { "→" } else { "->" };
        let mut hint = paint(mode, palette::SLATE, prefix);
        hint.push_str(&paint(
            mode,
            palette::TEXT_MUTED,
            &format!("{arrow} {}", first_line(action)),
        ));
        out.push(ansi::pad_to(&ansi::fit(&hint, style.width), style.width));
    }
    out
}

/// Pending operator gate rows with the exact resolution command.
pub fn interrupt_rows(intr: &InterruptView, prefix: &str, style: Style) -> Vec<String> {
    let mode = style.mode;
    let mut line = paint(mode, palette::SLATE, prefix);
    line.push_str(&paint(
        mode,
        palette::AMBER,
        &format!("! {} · {}", intr.kind, intr.interrupt_id),
    ));
    line.push(' ');
    line.push_str(&paint(mode, palette::TEXT, first_line(&intr.prompt)));
    let mut hint = paint(mode, palette::SLATE, prefix);
    hint.push_str(&paint(
        mode,
        palette::TEXT_MUTED,
        "cg resume --approve | cg resume --reject",
    ));
    vec![
        ansi::pad_to(&ansi::fit(&line, style.width), style.width),
        ansi::pad_to(&ansi::fit(&hint, style.width), style.width),
    ]
}

/// Trailing status line: `live` while running, outcome plus elapsed and cost
/// at rest. The seal is emitted separately by [`seal_line`].
pub fn summary_line(state: &InlineState, style: Style, final_frame: bool) -> String {
    let mode = style.mode;
    let mut right = String::new();
    if state.terminal || final_frame {
        let (glyph, tint) = match state.status.as_str() {
            "completed" => (if style.unicode { "✓" } else { "+" }, palette::EMERALD),
            "failed" => (if style.unicode { "✗" } else { "x" }, palette::CORAL),
            "interrupted" => ("!", palette::AMBER),
            _ => (if style.unicode { "⊘" } else { "-" }, palette::TEXT_MUTED),
        };
        let mut seg = paint(mode, tint, &format!("{glyph} {}", state.status));
        if state.elapsed_ms > 0 {
            seg.push_str("  ");
            seg.push_str(&paint(
                mode,
                palette::TEXT_MUTED,
                &format_ms(state.elapsed_ms),
            ));
        }
        if let Some(label) = cost_label(state) {
            seg.push_str("  ");
            seg.push_str(&paint(mode, palette::TEXT_DIM, &label));
        }
        right = seg;
    } else if state.is_busy() {
        right = paint(mode, palette::WATERMARK, "live");
    }
    with_right(String::new(), right, style.width)
}

/// Muted audit-seal line, emitted only when the run's audit chain is verified.
pub fn seal_line(state: &InlineState, style: Style) -> Option<String> {
    if !state.sealed {
        return None;
    }
    let run_chip = state
        .run_id
        .as_deref()
        .map(|id| format!(" · run_id={id}"))
        .unwrap_or_default();
    let text = format!("audit log sealed{run_chip}");
    Some(ansi::pad_to(
        &paint(style.mode, palette::TEXT_MUTED, &text),
        style.width,
    ))
}

/// Compose the full inline frame beneath the user's command.
///
/// Lines are transparent (no obsidian canvas) except the elevated diff card,
/// which keeps its own fill by design.
pub fn compose_frame(
    state: &InlineState,
    extras: RowExtras,
    diff_excerpt: Option<&diff::DiffExcerpt>,
    style: Style,
    final_frame: bool,
) -> Vec<String> {
    let mut lines = vec![header(state, style), divider(style)];
    let count = state.stages.len();
    for (idx, stage) in state.stages.iter().enumerate() {
        let is_last = idx + 1 == count;
        lines.push(stage_row(stage, state, &extras, is_last, style));
        let child_prefix = if is_last {
            "   "
        } else if style.unicode {
            "│   "
        } else {
            "|  "
        };
        if stage.key != "swarm" {
            continue;
        }
        if state.progress.total > 0 || !state.gates.is_empty() {
            let rail = progress::progress_line(
                &state.progress,
                &state.gates,
                style.width.saturating_sub(3),
                style.mode,
                style.unicode,
                style.phase,
            );
            let mut line = paint(style.mode, palette::SLATE, child_prefix);
            line.push_str(&rail);
            lines.push(ansi::pad_to(&ansi::fit(&line, style.width), style.width));
        }
        let workers = state.workers.len();
        for (widx, worker) in state.workers.iter().enumerate() {
            lines.push(worker_row(worker, child_prefix, widx + 1 == workers, style));
        }
        if let Some(excerpt) = diff_excerpt {
            if !excerpt.is_empty() {
                let card_prefix = if is_last { "   " } else { "│   " };
                lines.extend(diff::render(excerpt, card_prefix, style));
            }
        }
    }
    let tail_prefix = if count > 0 { "   " } else { "" };
    if let Some(err) = &state.error {
        lines.extend(error_rows(err, tail_prefix, style));
    }
    if let Some(intr) = &state.interrupt {
        lines.extend(interrupt_rows(intr, tail_prefix, style));
    }
    lines.push(summary_line(state, style, final_frame));
    if let Some(seal) = seal_line(state, style) {
        lines.push(seal);
    }
    lines
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::inline::state::RunContext;
    use serde_json::json;

    fn style(width: usize, mode: ColorMode) -> Style {
        Style::new(mode, true, width, 0)
    }

    fn sample() -> InlineState {
        let mut state = InlineState::default();
        state.set_context(RunContext {
            target: Some("src/rpc.rs".to_string()),
            posture: Some("swarm".to_string()),
            risk_score: Some(86.5),
            band: Some("block".to_string()),
            daemon_latency_ms: Some(0.8),
        });
        state.apply_projection(&json!({
            "run_id": "run-1", "seq": 9, "status": "running", "audit_verified": true,
            "progress": { "completed_units": 4, "total_units": 6, "percent": 67.0,
                "estimating": false },
            "cost": { "status": "settled", "total_cost_usd": 0.042 },
            "slots": [
                { "name": "recon", "status": "completed", "duration_ms": 12 },
                { "name": "blast", "status": "completed", "duration_ms": 24 },
                { "name": "analyst", "status": "completed", "duration_ms": 20 },
                { "name": "tester", "status": "completed", "duration_ms": 18 },
                { "name": "writer", "status": "completed", "duration_ms": 580,
                    "summary": "src/rpc.rs:142" },
                { "name": "sandbox_verify", "status": "completed", "duration_ms": 310,
                    "summary": "invariants" },
                { "name": "verifier_correctness", "status": "running" },
                { "name": "verifier_security", "status": "pending" },
                { "name": "verifier_contract", "status": "pending" },
                { "name": "skill_curator", "status": "pending" }
            ]
        }));
        state.tick(1420);
        state
    }

    #[test]
    fn header_carries_wordmark_and_telemetry_without_seal() {
        let text = ansi::strip_ansi(&header(&sample(), style(100, ColorMode::Plain)));
        assert!(text.contains("codeguardian"));
        assert!(text.contains("daemon 0.8ms"));
        assert!(text.contains("swarm"));
        assert!(!text.contains("sealed"));
    }

    #[test]
    fn header_degrades_without_wrapping() {
        for width in [24usize, 40, 60, 100] {
            let line = header(&sample(), style(width, ColorMode::TrueColor));
            assert_eq!(ansi::display_width(&line), width);
        }
    }

    #[test]
    fn every_frame_line_fits_the_terminal() {
        let state = sample();
        for width in [24usize, 48, 80, 120] {
            let frame = compose_frame(
                &state,
                RowExtras::default(),
                None,
                style(width, ColorMode::TrueColor),
                false,
            );
            assert!(!frame.is_empty());
            for line in frame {
                assert_eq!(ansi::display_width(&line), width);
            }
        }
    }

    #[test]
    fn plain_frame_contains_no_escape_sequences() {
        let frame = compose_frame(
            &sample(),
            RowExtras::default(),
            None,
            style(80, ColorMode::Plain),
            false,
        );
        for line in frame {
            assert!(!line.contains('\x1b'));
        }
    }

    #[test]
    fn absent_extras_render_no_fabricated_payload() {
        let frame = compose_frame(
            &sample(),
            RowExtras::default(),
            None,
            style(100, ColorMode::Plain),
            false,
        );
        let joined = frame.join("\n");
        assert!(!joined.contains("crates"));
        assert!(!joined.contains("files"));
        assert!(joined.contains("src/rpc.rs"));
        assert!(joined.contains("86.5"));
        assert!(joined.contains("BLOCK"));
    }

    #[test]
    fn supplied_extras_render_chain_and_diff_stats() {
        let extras = RowExtras {
            blast_crates: Some(3),
            blast_chain: vec!["rpc".into(), "hud".into(), "bus".into()],
            plan_files: Some(3),
            plan_added: Some(18),
            plan_removed: Some(11),
        };
        let frame = compose_frame(&sample(), extras, None, style(120, ColorMode::Plain), false);
        let joined = frame.join("\n");
        assert!(joined.contains("3 crates"));
        assert!(joined.contains("rpc"));
        assert!(joined.contains("hud"));
        assert!(joined.contains("+18"));
        assert!(joined.contains("-11"));
    }

    #[test]
    fn zero_stats_are_suppressed() {
        let extras = RowExtras {
            blast_crates: Some(0),
            blast_chain: Vec::new(),
            plan_files: Some(0),
            plan_added: Some(0),
            plan_removed: Some(0),
        };
        let frame = compose_frame(&sample(), extras, None, style(120, ColorMode::Plain), false);
        let joined = frame.join("\n");
        assert!(!joined.contains("0 crates"));
        assert!(!joined.contains("+0"));
        assert!(!joined.contains("-0"));
    }

    #[test]
    fn proceed_band_pill_is_suppressed() {
        let mut state = sample();
        state.context.risk_score = Some(0.0);
        state.context.band = Some("proceed".to_string());
        let frame = compose_frame(
            &state,
            RowExtras::default(),
            None,
            style(120, ColorMode::Plain),
            false,
        );
        assert!(!frame.join("\n").contains("PROCEED"));
    }

    #[test]
    fn seal_line_emitted_only_when_verified() {
        let mut state = sample();
        state.sealed = true;
        state.run_id = Some("run-1".to_string());
        let seal = seal_line(&state, style(80, ColorMode::Plain)).expect("seal present");
        assert!(seal.contains("audit log sealed"));
        state.sealed = false;
        assert!(seal_line(&state, style(80, ColorMode::Plain)).is_none());
    }

    #[test]
    fn diff_card_rendered_under_swarm_when_supplied() {
        let excerpt = diff::parse_excerpt("@@ -1,1 +1,1 @@\n-old line\n+new line\n", 4);
        let frame = compose_frame(
            &sample(),
            RowExtras::default(),
            Some(&excerpt),
            style(100, ColorMode::Plain),
            false,
        );
        let joined = frame.join("\n");
        assert!(joined.contains("+ new line"));
        assert!(joined.contains("- old line"));
    }

    #[test]
    fn tree_rows_carry_no_background_fill() {
        let frame = compose_frame(
            &sample(),
            RowExtras::default(),
            None,
            style(100, ColorMode::TrueColor),
            false,
        );
        for line in &frame {
            let plain = ansi::strip_ansi(line);
            if plain.contains("recon") || plain.contains("blast") || plain.contains("swarm") {
                assert!(
                    !line.starts_with(&ansi::bg(ColorMode::TrueColor, palette::CANVAS)),
                    "tree row must not be canvas-painted: {plain}"
                );
            }
        }
    }

    #[test]
    fn terminal_unpriced_run_reports_tokens_not_zero_dollars() {
        let mut state = InlineState::default();
        state.apply_projection(&json!({
            "run_id": "run-local", "seq": 9, "status": "completed",
            "cost": {
                "status": "pending", "total_cost_usd": null,
                "input_tokens": 500, "output_tokens": 120,
                "settled_calls": 0, "unpriced_calls": 2
            },
            "slots": [
                { "name": "recon", "status": "completed" },
                { "name": "writer", "status": "completed" }
            ]
        }));
        assert_eq!(cost_label(&state).as_deref(), Some("unpriced · 620 tokens"));
        let frame = compose_frame(
            &state,
            RowExtras::default(),
            None,
            style(100, ColorMode::Plain),
            true,
        );
        let joined = frame.join("\n");
        assert!(joined.contains("unpriced · 620 tokens"));
        assert!(!joined.contains("$0.000"));
    }

    #[test]
    fn terminal_run_without_model_calls_reports_no_cost() {
        let mut state = InlineState::default();
        state.apply_projection(&json!({
            "run_id": "run-fail", "seq": 6, "status": "failed",
            "cost": { "status": "pending", "total_cost_usd": null },
            "slots": [{ "name": "recon", "status": "completed" }]
        }));
        assert!(cost_label(&state).is_none());
    }

    #[test]
    fn live_pending_cost_still_reads_pending() {
        let mut state = InlineState::default();
        state.apply_projection(&json!({
            "run_id": "run-live", "seq": 1, "status": "running",
            "cost": { "status": "pending", "total_cost_usd": null },
            "slots": [{ "name": "recon", "status": "running" }]
        }));
        assert_eq!(cost_label(&state).as_deref(), Some("cost pending"));
    }

    #[test]
    fn mixed_run_reports_settled_usd_and_unpriced_count() {
        let mut state = InlineState::default();
        state.apply_projection(&json!({
            "run_id": "run-mixed", "seq": 9, "status": "completed",
            "cost": {
                "status": "settled", "total_cost_usd": 0.00125,
                "input_tokens": 900, "output_tokens": 300,
                "settled_calls": 1, "unpriced_calls": 3
            },
            "slots": [{ "name": "writer", "status": "completed" }]
        }));
        assert_eq!(cost_label(&state).as_deref(), Some("$0.001 · 3 unpriced"));
    }

    #[test]
    fn timings_are_flush_right_and_workers_are_nested() {
        let frame = compose_frame(
            &sample(),
            RowExtras::default(),
            None,
            style(90, ColorMode::Plain),
            false,
        );
        let recon = frame
            .iter()
            .find(|l| l.contains("recon"))
            .expect("recon row present");
        assert!(recon.trim_end().ends_with("12ms"));
        assert!(frame.iter().any(|l| l.contains("├──") || l.contains("╰──")));
        assert!(frame.iter().any(|l| l.contains("live")));
    }
}
