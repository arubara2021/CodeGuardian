//! Segmented gradient progress rail, verification gate pills, and mini bars.
//!
//! Every function is pure: resolved values plus a color mode in, one styled
//! fragment out. Widths are counted in display columns with escape sequences
//! excluded, so composition never drifts. The unfilled track is a recessed
//! solid block (the "groove") so the rail reads as a bar even when empty,
//! gate boundaries cut through as hairline notches, and the leading edge
//! shimmers between ice and lavender while the run animates.

use std::collections::BTreeSet;

use super::ansi::{self, ColorMode};
use super::palette;
use super::state::{GatePill, ProgressView, StepState};
use crate::theme::{lerp_linear, Rgb};

/// Widest progress rail, in terminal columns.
const RAIL_MAX: usize = 34;
/// Narrowest rail before the layout drops it and keeps only the percentage.
const RAIL_MIN: usize = 8;

fn bold(mode: ColorMode) -> &'static str {
    if mode == ColorMode::Plain {
        ""
    } else {
        "\x1b[1m"
    }
}

/// Emit a foreground SGR only when the color actually changes.
fn push_color(out: &mut String, mode: ColorMode, rgb: Rgb, last: &mut Option<Rgb>) {
    if *last == Some(rgb) {
        return;
    }
    out.push_str(&ansi::fg(mode, rgb));
    *last = Some(rgb);
}

/// Column indices of the vertical gate notches inside a rail of `width`.
fn notch_columns(width: usize, gates: usize) -> BTreeSet<usize> {
    let mut set = BTreeSet::new();
    if gates < 2 || width < gates {
        return set;
    }
    for k in 1..gates {
        let col = (k * width) / gates;
        if col > 0 && col < width {
            set.insert(col);
        }
    }
    set
}

/// Render the segmented gradient rail.
///
/// The gradient spans the filled portion; the leading edge cell (the partial
/// glyph when present, otherwise the last whole block) shimmers between ice
/// and lavender on alternating animation phases. Empty cells draw a recessed
/// solid block in `palette::TRACK` so the rail is always visible as a groove.
pub fn rail(
    fraction: Option<f64>,
    gates: usize,
    width: usize,
    mode: ColorMode,
    unicode: bool,
    phase: usize,
) -> String {
    if width == 0 {
        return String::new();
    }
    let frac = fraction.unwrap_or(0.0).clamp(0.0, 1.0);
    let (full, partial) = ansi::bar_cells(width, frac);
    let filled = full + usize::from(partial.is_some());
    let notches = notch_columns(width, gates);
    let (block, cut) = if unicode { ("█", "│") } else { ("#", "|") };
    let notch_off = lerp_linear(palette::SLATE, palette::TEXT_MUTED, 0.45);
    let mut out = String::with_capacity(width * 12);
    let mut last: Option<Rgb> = None;

    for col in 0..width {
        let is_partial = col == full && partial.is_some();
        let is_filled = col < full || is_partial;
        if notches.contains(&col) {
            let tint = if is_filled {
                palette::CANVAS
            } else {
                notch_off
            };
            push_color(&mut out, mode, tint, &mut last);
            out.push_str(cut);
            continue;
        }
        if is_filled {
            let is_head = is_partial || (partial.is_none() && full > 0 && col + 1 == full);
            let tint = if is_head {
                if phase % 2 == 0 {
                    palette::ICE
                } else {
                    palette::LAVENDER
                }
            } else {
                let t = if filled > 1 {
                    col as f64 / (filled - 1) as f64
                } else {
                    1.0
                };
                ansi::progress_gradient(t)
            };
            push_color(&mut out, mode, tint, &mut last);
            if is_partial {
                out.push(partial.unwrap_or('█'));
            } else {
                out.push_str(block);
            }
        } else {
            // Visible groove: the empty track is a recessed solid block so
            // the rail reads as a bar even when nothing has run yet.
            push_color(&mut out, mode, palette::TRACK, &mut last);
            out.push_str(block);
        }
    }
    out.push_str(ansi::reset(mode));
    out
}

/// Compact bar used on worker branches. The empty track is the same recessed
/// groove as the main rail.
pub fn mini_bar(fraction: f64, width: usize, tint: Rgb, mode: ColorMode, unicode: bool) -> String {
    if width == 0 {
        return String::new();
    }
    let (full, partial) = ansi::bar_cells(width, fraction);
    let (block, _) = if unicode { ("█", " ") } else { ("#", "-") };
    let mut out = String::new();
    let mut last: Option<Rgb> = None;
    for col in 0..width {
        if col < full {
            push_color(&mut out, mode, tint, &mut last);
            out.push_str(block);
        } else if col == full {
            if let Some(glyph) = partial {
                push_color(&mut out, mode, tint, &mut last);
                out.push(glyph);
            } else {
                push_color(&mut out, mode, palette::TRACK, &mut last);
                out.push_str(block);
            }
        } else {
            push_color(&mut out, mode, palette::TRACK, &mut last);
            out.push_str(block);
        }
    }
    out.push_str(ansi::reset(mode));
    out
}

/// Glyph and tint for one verification gate. Running gates read as a violet
/// open chip so active verification matches the reference design language.
fn gate_glyph(state: StepState, unicode: bool, _phase: usize) -> (&'static str, Rgb) {
    match state {
        StepState::Done => (if unicode { "✓" } else { "+" }, palette::EMERALD),
        StepState::Failed => (if unicode { "✗" } else { "x" }, palette::CORAL),
        StepState::Running => (if unicode { "○" } else { "o" }, palette::LAVENDER),
        StepState::Cancelled => (if unicode { "⊘" } else { "-" }, palette::TEXT_MUTED),
        StepState::Skipped | StepState::Pending => {
            (if unicode { "·" } else { "." }, palette::TEXT_MUTED)
        }
    }
}

/// Render the inline gate strip, for example `[1✓][2✓][3○][4·]`.
///
/// The pill count comes from the projection; nothing is hardcoded.
pub fn gate_pills(gates: &[GatePill], mode: ColorMode, unicode: bool, phase: usize) -> String {
    if gates.is_empty() {
        return String::new();
    }
    let mut out = String::new();
    for gate in gates {
        let (glyph, tint) = gate_glyph(gate.state, unicode, phase);
        out.push_str(&ansi::fg(mode, palette::SLATE));
        out.push('[');
        out.push_str(&ansi::fg(mode, palette::TEXT_DIM));
        out.push_str(&gate.index.to_string());
        out.push_str(&ansi::fg(mode, tint));
        out.push_str(glyph);
        out.push_str(&ansi::fg(mode, palette::SLATE));
        out.push(']');
    }
    out.push_str(ansi::reset(mode));
    out
}

/// Bold percentage, or an honest marker while the denominator is unknown.
pub fn percent_label(view: &ProgressView, mode: ColorMode, unicode: bool) -> String {
    match view.percent {
        Some(pct) => format!(
            "{}{}{:.0}%{}",
            bold(mode),
            ansi::fg(mode, palette::TEXT),
            pct.clamp(0.0, 100.0),
            ansi::reset(mode)
        ),
        None => format!(
            "{}{}{}",
            ansi::fg(mode, palette::TEXT_MUTED),
            if unicode { "…" } else { "..." },
            ansi::reset(mode)
        ),
    }
}

/// Compose rail, percentage, and gate pills into one width-bounded line.
pub fn progress_line(
    view: &ProgressView,
    gates: &[GatePill],
    width: usize,
    mode: ColorMode,
    unicode: bool,
    phase: usize,
) -> String {
    if width == 0 {
        return String::new();
    }
    let pct = percent_label(view, mode, unicode);
    let pills = gate_pills(gates, mode, unicode, phase);
    let pct_w = ansi::display_width(&pct);
    let pills_w = ansi::display_width(&pills);
    let mut fixed = pct_w + 2;
    if pills_w > 0 {
        fixed += pills_w + 2;
    }
    let rail_w = width.saturating_sub(fixed).min(RAIL_MAX);
    let mut out = String::new();
    if rail_w >= RAIL_MIN {
        out.push_str(&rail(
            view.percent.map(|p| p / 100.0),
            gates.len(),
            rail_w,
            mode,
            unicode,
            phase,
        ));
        out.push_str("  ");
    }
    out.push_str(&pct);
    if pills_w > 0 && ansi::display_width(&out) + 2 + pills_w <= width {
        out.push_str("  ");
        out.push_str(&pills);
    }
    ansi::fit(&out, width)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn gates(n: usize) -> Vec<GatePill> {
        (0..n)
            .map(|i| GatePill {
                index: i + 1,
                state: if i == 0 {
                    StepState::Done
                } else {
                    StepState::Pending
                },
            })
            .collect()
    }

    #[test]
    fn rail_occupies_exact_width() {
        for width in [0usize, 1, 8, 20, 34] {
            let bar = rail(Some(0.67), 6, width, ColorMode::TrueColor, true, 0);
            assert_eq!(ansi::display_width(&bar), width);
        }
    }

    #[test]
    fn empty_rail_draws_groove_blocks() {
        // With no fill, every cell must be a visible groove block — the
        // rail is still readable as a bar, not as empty whitespace.
        let plain = ansi::strip_ansi(&rail(Some(0.0), 0, 10, ColorMode::Plain, true, 0));
        assert_eq!(plain.chars().filter(|c| *c == '█').count(), 10);
    }

    #[test]
    fn full_rail_is_completely_filled() {
        let plain = ansi::strip_ansi(&rail(Some(1.0), 0, 10, ColorMode::Plain, true, 0));
        assert_eq!(plain.chars().filter(|c| *c == '█').count(), 10);
    }

    #[test]
    fn estimating_still_draws_groove() {
        let plain = ansi::strip_ansi(&rail(None, 0, 12, ColorMode::Plain, true, 0));
        assert_eq!(plain.chars().filter(|c| *c == '█').count(), 12);
    }

    #[test]
    fn notches_match_gate_boundaries() {
        let bar = ansi::strip_ansi(&rail(Some(1.0), 4, 12, ColorMode::Plain, true, 0));
        // Notches are only drawn inside the filled portion; at 100% fill
        // they become CANVAS-colored cuts — count them on the visible output.
        assert_eq!(bar.chars().filter(|c| *c == '│').count(), 3);
        assert_eq!(notch_columns(12, 1).len(), 0);
        assert_eq!(notch_columns(2, 8).len(), 0);
    }

    #[test]
    fn plain_mode_emits_no_escapes() {
        let bar = rail(Some(0.5), 4, 16, ColorMode::Plain, false, 0);
        assert!(!bar.contains('\x1b'));
        let pills = gate_pills(&gates(3), ColorMode::Plain, false, 0);
        assert!(!pills.contains('\x1b'));
    }

    #[test]
    fn gate_pills_count_comes_from_input() {
        assert!(gate_pills(&[], ColorMode::Plain, true, 0).is_empty());
        let plain = ansi::strip_ansi(&gate_pills(&gates(6), ColorMode::Plain, true, 0));
        assert_eq!(plain.matches('[').count(), 6);
        assert!(plain.contains("[1✓]"));
    }

    #[test]
    fn running_gate_uses_violet_open_chip() {
        let running = vec![GatePill {
            index: 3,
            state: StepState::Running,
        }];
        let plain = ansi::strip_ansi(&gate_pills(&running, ColorMode::Plain, true, 0));
        assert!(plain.contains("[3○]"));
    }

    #[test]
    fn percent_is_honest_while_estimating() {
        let view = ProgressView {
            completed: 0,
            total: 0,
            percent: None,
            estimating: true,
        };
        let label = ansi::strip_ansi(&percent_label(&view, ColorMode::Plain, true));
        assert_eq!(label, "…");
    }

    #[test]
    fn mini_bar_and_progress_line_respect_width() {
        assert_eq!(
            ansi::display_width(&mini_bar(
                1.0,
                4,
                palette::EMERALD,
                ColorMode::TrueColor,
                true
            )),
            4
        );
        let view = ProgressView {
            completed: 4,
            total: 6,
            percent: Some(67.0),
            estimating: false,
        };
        for width in [0usize, 6, 24, 80] {
            let line = progress_line(&view, &gates(6), width, ColorMode::TrueColor, true, 0);
            assert!(ansi::display_width(&line) <= width);
        }
    }

    #[test]
    fn shimmer_pulses_at_leading_edge() {
        // 0.5 of 20 columns is exactly 10 whole cells with no partial glyph,
        // so the shimmer must live on the last whole block, not a partial one.
        let bar_phase0 = rail(Some(0.5), 0, 20, ColorMode::TrueColor, true, 0);
        let bar_phase1 = rail(Some(0.5), 0, 20, ColorMode::TrueColor, true, 1);
        assert_ne!(bar_phase0, bar_phase1);
        assert!(bar_phase0.contains(&ansi::fg(ColorMode::TrueColor, palette::ICE)));
        assert!(bar_phase1.contains(&ansi::fg(ColorMode::TrueColor, palette::LAVENDER)));
    }
}
