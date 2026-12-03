//! ANSI primitives for the inline stream renderer: color degradation, cursor
//! control, sub-cell fractional bars, display-width measurement, gradient math
//! for the wordmark banner, layout/clear primitives, and the opt-in terminal
//! theme handshake.
//!
//! The inline palette is declared here rather than in `crate::theme` so the
//! HUD/TUI token set and its contrast tests remain unchanged. Every helper is a
//! pure function of its inputs: callers compose resolved tokens and never embed
//! raw RGB literals at render sites.

use std::fmt::Write as _;

use crate::theme::{lerp_linear, Rgb};

/// Inline design tokens. Values match the approved visual specification.
pub mod palette {
    use crate::theme::Rgb;

    /// Deep obsidian terminal canvas.
    pub const CANVAS: Rgb = (9, 9, 13);
    /// Elevated inline code card fill.
    pub const CARD: Rgb = (16, 18, 27);
    /// Tree lines, hairlines, and structural connectors.
    pub const SLATE: Rgb = (35, 37, 51);
    /// Primary text.
    pub const TEXT: Rgb = (255, 255, 255);
    /// Secondary text.
    pub const TEXT_DIM: Rgb = (148, 163, 184);
    /// Tertiary text, timings, hints.
    pub const TEXT_MUTED: Rgb = (100, 116, 139);
    /// Pastel lavender accent.
    pub const LAVENDER: Rgb = (139, 124, 246);
    /// Gradient origin.
    pub const VIOLET_DEEP: Rgb = (110, 86, 207);
    /// Verification marks and added diff lines.
    pub const EMERALD: Rgb = (52, 211, 153);
    /// Daemon telemetry and node chains.
    pub const SKY: Rgb = (96, 165, 250);
    /// Active states and gate tags.
    pub const AMBER: Rgb = (251, 191, 36);
    /// Block alerts and removed diff lines.
    pub const CORAL: Rgb = (248, 113, 113);
    /// Gradient leading edge.
    pub const ICE: Rgb = (255, 255, 255);

    /// Unfilled progress rail track, painted as a solid block.
    ///
    /// Deliberately darker than [`SLATE`] so the empty rail reads as recessed
    /// glass beneath the gradient fill instead of dithered noise.
    pub const TRACK: Rgb = (24, 26, 36);
    /// Hairline border for elevated cards and diff wells.
    #[allow(dead_code)]
    pub const CARD_BORDER: Rgb = (42, 45, 62);
    /// Decorative watermark tint; never carries information on its own.
    pub const WATERMARK: Rgb = (56, 60, 80);
    /// Emerald spark crest above the wordmark banner.
    pub const SPARK: Rgb = (102, 231, 183);
}

/// Terminal color capability, resolved once at renderer construction.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ColorMode {
    TrueColor,
    Ansi256,
    Ansi16,
    Plain,
}

/// Reset all attributes.
pub const RESET: &str = "\x1b[0m";

/// Reset sequence for the active color mode (empty when `Plain`).
///
/// Emitting `RESET` unconditionally leaks escapes into plain-text output, so
/// every composer must use this instead of the raw constant.
pub fn reset(mode: ColorMode) -> &'static str {
    if mode == ColorMode::Plain {
        ""
    } else {
        RESET
    }
}

const CUBE_LEVELS: [u8; 6] = [0, 95, 135, 175, 215, 255];

const ANSI16: [Rgb; 16] = [
    (0, 0, 0),
    (170, 0, 0),
    (0, 170, 0),
    (170, 85, 0),
    (0, 0, 170),
    (170, 0, 170),
    (0, 170, 170),
    (170, 170, 170),
    (85, 85, 85),
    (255, 85, 85),
    (85, 255, 85),
    (255, 255, 85),
    (85, 85, 255),
    (255, 85, 255),
    (85, 255, 255),
    (255, 255, 255),
];

fn env_non_empty(key: &str) -> Option<String> {
    std::env::var(key)
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
}

/// Resolve color support from `NO_COLOR`, `COLORTERM`, and `TERM`.
pub fn detect_color_mode() -> ColorMode {
    if env_non_empty("NO_COLOR").is_some() {
        return ColorMode::Plain;
    }
    let term = env_non_empty("TERM").unwrap_or_default();
    if term == "dumb" {
        return ColorMode::Plain;
    }
    if let Ok(ct) = std::env::var("COLORTERM") {
        let ct = ct.to_ascii_lowercase();
        if ct.contains("truecolor") || ct.contains("24bit") {
            return ColorMode::TrueColor;
        }
    }
    if term.contains("256color") {
        return ColorMode::Ansi256;
    }
    ColorMode::Ansi16
}

/// Resolve glyph support. Non-UTF-8 locales fall back to ASCII bar cells.
pub fn detect_unicode() -> bool {
    if env_non_empty("CG_ASCII").is_some() {
        return false;
    }
    let locale = env_non_empty("LC_ALL")
        .or_else(|| env_non_empty("LANG"))
        .unwrap_or_default()
        .to_ascii_lowercase();
    locale.is_empty() || locale.contains("utf-8") || locale.contains("utf8")
}

fn dist(a: Rgb, b: Rgb) -> i32 {
    let dr = i32::from(a.0) - i32::from(b.0);
    let dg = i32::from(a.1) - i32::from(b.1);
    let db = i32::from(a.2) - i32::from(b.2);
    dr * dr + dg * dg + db * db
}

fn nearest_cube(value: u8) -> usize {
    let mut best = 0;
    let mut best_d = i32::MAX;
    for (idx, &level) in CUBE_LEVELS.iter().enumerate() {
        let d = (i32::from(value) - i32::from(level)).abs();
        if d < best_d {
            best_d = d;
            best = idx;
        }
    }
    best
}

/// Nearest xterm-256 index for an RGB triple (color cube or grayscale ramp).
pub fn to_256(rgb: Rgb) -> u8 {
    let ri = nearest_cube(rgb.0);
    let gi = nearest_cube(rgb.1);
    let bi = nearest_cube(rgb.2);
    let cube_rgb = (CUBE_LEVELS[ri], CUBE_LEVELS[gi], CUBE_LEVELS[bi]);
    let cube_code = 16 + 36 * ri + 6 * gi + bi;
    let avg = (i32::from(rgb.0) + i32::from(rgb.1) + i32::from(rgb.2)) / 3;
    let gray_idx = (((avg - 8) + 5) / 10).clamp(0, 23) as usize;
    let gray_level = (8 + 10 * gray_idx) as u8;
    let gray_rgb = (gray_level, gray_level, gray_level);
    if dist(rgb, gray_rgb) < dist(rgb, cube_rgb) {
        (232 + gray_idx) as u8
    } else {
        cube_code as u8
    }
}

fn nearest_16(rgb: Rgb) -> usize {
    let mut best = 0;
    let mut best_d = i32::MAX;
    for (idx, &candidate) in ANSI16.iter().enumerate() {
        let d = dist(rgb, candidate);
        if d < best_d {
            best_d = d;
            best = idx;
        }
    }
    best
}

/// Foreground SGR sequence for the active color mode (empty when `Plain`).
pub fn fg(mode: ColorMode, rgb: Rgb) -> String {
    match mode {
        ColorMode::TrueColor => format!("\x1b[38;2;{};{};{}m", rgb.0, rgb.1, rgb.2),
        ColorMode::Ansi256 => format!("\x1b[38;5;{}m", to_256(rgb)),
        ColorMode::Ansi16 => {
            let idx = nearest_16(rgb);
            if idx < 8 {
                format!("\x1b[{}m", 30 + idx)
            } else {
                format!("\x1b[{}m", 90 + idx - 8)
            }
        }
        ColorMode::Plain => String::new(),
    }
}

/// Background SGR sequence for the active color mode (empty when `Plain`).
pub fn bg(mode: ColorMode, rgb: Rgb) -> String {
    match mode {
        ColorMode::TrueColor => format!("\x1b[48;2;{};{};{}m", rgb.0, rgb.1, rgb.2),
        ColorMode::Ansi256 => format!("\x1b[48;5;{}m", to_256(rgb)),
        ColorMode::Ansi16 => {
            let idx = nearest_16(rgb);
            if idx < 8 {
                format!("\x1b[{}m", 40 + idx)
            } else {
                format!("\x1b[{}m", 100 + idx - 8)
            }
        }
        ColorMode::Plain => String::new(),
    }
}

/// Three-stop progress gradient: deep violet to lavender to ice white.
pub fn progress_gradient(t: f64) -> Rgb {
    let t = t.clamp(0.0, 1.0);
    if t <= 0.5 {
        lerp_linear(palette::VIOLET_DEEP, palette::LAVENDER, t * 2.0)
    } else {
        lerp_linear(palette::LAVENDER, palette::ICE, (t - 0.5) * 2.0)
    }
}

/// Vertical wordmark gradient: ice crest through lavender to deep violet base.
///
/// The inverse orientation of [`progress_gradient`], so block-pixel banners
/// read as lit from above: `t = 0.0` is the top row, `t = 1.0` the baseline.
pub fn banner_gradient(t: f64) -> Rgb {
    let t = t.clamp(0.0, 1.0);
    if t <= 0.5 {
        lerp_linear(palette::ICE, palette::LAVENDER, t * 2.0)
    } else {
        lerp_linear(palette::LAVENDER, palette::VIOLET_DEEP, (t - 0.5) * 2.0)
    }
}

/// Checkerboard dither between two adjacent gradient stops.
///
/// Alternating cells by `(column + row)` parity dissolves the hard band edge
/// that row-quantized gradients produce on block pixels, at zero extra height
/// cost. Both stops must come from [`banner_gradient`] to stay on-ramp.
pub fn checker_dither(top: Rgb, bottom: Rgb, column: usize, row: usize) -> Rgb {
    if (column + row) & 1 == 0 {
        top
    } else {
        bottom
    }
}

/// Move the cursor up `n` rows (empty when `n == 0`).
pub fn cursor_up(n: usize) -> String {
    if n == 0 {
        String::new()
    } else {
        format!("\x1b[{n}A")
    }
}

/// Return to column zero.
pub const fn cursor_home_column() -> &'static str {
    "\r"
}

/// Erase from the cursor to the end of the line.
pub const fn erase_to_eol() -> &'static str {
    "\x1b[K"
}

/// Hide the cursor while the live region animates.
pub const fn hide_cursor() -> &'static str {
    "\x1b[?25l"
}

/// Restore the cursor.
pub const fn show_cursor() -> &'static str {
    "\x1b[?25h"
}

/// Clear the visible screen and return the cursor to the home position.
///
/// Emits `CSI 2 J` (erase entire display) followed by `CSI H` (cursor home).
/// Returns an empty string in `Plain` mode so piped output never carries
/// control codes. Used by full-screen surfaces before painting a fresh frame.
#[allow(dead_code)]
pub fn clear_screen(mode: ColorMode) -> &'static str {
    if mode == ColorMode::Plain {
        ""
    } else {
        "\x1b[2J\x1b[H"
    }
}

/// Clear the visible screen, the scrollback buffer, and home the cursor.
///
/// Emits `CSI 3 J` (erase scrollback) in addition to [`clear_screen`]. Returns
/// an empty string in `Plain` mode. Used when a surface must own the whole
/// terminal history, not just the visible viewport.
#[allow(dead_code)]
pub fn clear_scrollback(mode: ColorMode) -> &'static str {
    if mode == ColorMode::Plain {
        ""
    } else {
        "\x1b[2J\x1b[3J\x1b[H"
    }
}

/// Environment opt-in for terminal-wide theme mutation.
pub const OSC_THEME_ENV: &str = "CODEGUARDIAN_OSC_THEME";

/// String Terminator used to close OSC sequences (`ESC \`).
const OSC_ST: &str = "\x1b\\";

/// Pure predicate behind [`osc_theme_enabled`], kept separate so the parsing
/// rules are testable without mutating process environment.
fn osc_enabled_from(value: Option<&str>) -> bool {
    match value.map(str::trim).filter(|v| !v.is_empty()) {
        None => false,
        Some(raw) => !matches!(
            raw.to_ascii_lowercase().as_str(),
            "0" | "false" | "off" | "no"
        ),
    }
}

/// True when the operator opted into repainting the terminal background.
///
/// Off by default: OSC 11 mutates the emulator profile beyond our scrollback
/// region and support is uneven across terminals, so it stays explicit.
pub fn osc_theme_enabled() -> bool {
    osc_enabled_from(std::env::var(OSC_THEME_ENV).ok().as_deref())
}

/// OSC 11 sequence repainting the terminal background to `rgb`.
pub fn osc11_background(rgb: Rgb) -> String {
    format!(
        "\x1b]11;#{:02x}{:02x}{:02x}{}",
        rgb.0, rgb.1, rgb.2, OSC_ST
    )
}

/// OSC 110 sequence restoring the emulator's default background.
pub fn osc11_reset() -> String {
    format!("\x1b]110;{}", OSC_ST)
}

/// Gated convenience: background repaint, or empty when the opt-in is absent.
pub fn themed_background(rgb: Rgb) -> String {
    if osc_theme_enabled() {
        osc11_background(rgb)
    } else {
        String::new()
    }
}

/// Gated convenience: background restore, or empty when the opt-in is absent.
pub fn themed_background_reset() -> String {
    if osc_theme_enabled() {
        osc11_reset()
    } else {
        String::new()
    }
}

const EIGHTHS: [char; 8] = ['█', '▇', '▆', '▅', '▄', '▃', '▂', '▁'];

/// Partial block glyph for `eighths` in `1..=8`, or `None` for zero.
pub fn fraction_cell(eighths: usize) -> Option<char> {
    match eighths {
        0 => None,
        n => Some(EIGHTHS[n.min(8) - 1]),
    }
}

/// Split a fractional fill into whole cells plus an optional partial cell.
pub fn bar_cells(width: usize, fraction: f64) -> (usize, Option<char>) {
    if width == 0 {
        return (0, None);
    }
    let total_eighths = (fraction.clamp(0.0, 1.0) * width as f64 * 8.0).round() as usize;
    let full = (total_eighths / 8).min(width);
    let remainder = total_eighths % 8;
    if full >= width {
        (width, None)
    } else {
        (full, fraction_cell(remainder))
    }
}

/// Remove CSI escape sequences from a string.
pub fn strip_ansi(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut chars = input.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\x1b' && chars.peek() == Some(&'[') {
            chars.next();
            for c in chars.by_ref() {
                if c.is_ascii_alphabetic() {
                    break;
                }
            }
            continue;
        }
        out.push(ch);
    }
    out
}

/// Visible column count, ignoring escape sequences.
pub fn display_width(input: &str) -> usize {
    strip_ansi(input).chars().count()
}

/// Clamp a styled line to `width` columns, preserving SGR codes.
pub fn fit(line: &str, width: usize) -> String {
    if width == 0 {
        return String::new();
    }
    if display_width(line) <= width {
        return line.to_string();
    }
    let budget = width - 1;
    let mut out = String::with_capacity(line.len());
    let mut visible = 0usize;
    let mut chars = line.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\x1b' {
            out.push(ch);
            if chars.peek() == Some(&'[') {
                out.push('[');
                chars.next();
                for c in chars.by_ref() {
                    out.push(c);
                    if c.is_ascii_alphabetic() {
                        break;
                    }
                }
            }
            continue;
        }
        if visible >= budget {
            break;
        }
        out.push(ch);
        visible += 1;
    }
    out.push('…');
    out.push_str(RESET);
    out
}

/// Pad a styled line to exactly `width` visible columns.
pub fn pad_to(line: &str, width: usize) -> String {
    let clamped = fit(line, width);
    let gap = width.saturating_sub(display_width(&clamped));
    let mut out = clamped;
    if gap > 0 {
        let _ = write!(out, "{}", " ".repeat(gap));
    }
    out
}

/// Center a styled line within `width` columns, padding both sides.
///
/// The line is first clamped to `width` (so it can never wrap), then padded
/// with a left margin of `(width - visible) / 2` and a right margin to reach
/// exactly `width`. Escape sequences are preserved and excluded from the width
/// arithmetic, so centered banners and taglines stay aligned at any size.
#[allow(dead_code)]
pub fn center_line(line: &str, width: usize) -> String {
    let clamped = fit(line, width);
    let visible = display_width(&clamped);
    if visible >= width {
        return clamped;
    }
    let left = (width - visible) / 2;
    let mut out = String::with_capacity(clamped.len() + width);
    out.push_str(&" ".repeat(left));
    out.push_str(&clamped);
    let _ = write!(out, "{}", " ".repeat(width - visible - left));
    out
}

/// Paint a composed line onto the obsidian canvas across its full width.
///
/// Re-asserts the canvas background after every internal reset so padding and
/// gaps stay obsidian, while a segment's own background (e.g. the diff card)
/// survives between its own bg and reset. Plain mode strips all escapes.
pub fn paint_canvas(line: &str, width: usize, mode: ColorMode) -> String {
    if mode == ColorMode::Plain {
        return pad_to(&strip_ansi(line), width);
    }
    let bg_canvas = bg(mode, palette::CANVAS);
    let reassert = format!("{}{}", RESET, bg_canvas);
    let mut body = line.replace(RESET, &reassert);
    if display_width(&body) < width {
        let gap = width - display_width(&body);
        body.push_str(&" ".repeat(gap));
    }
    format!("{}{}{}", bg_canvas, body, RESET)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cube_and_grayscale_indices_stay_in_range() {
        for rgb in [
            (0u8, 0u8, 0u8),
            (255, 255, 255),
            (128, 128, 128),
            (9, 9, 13),
        ] {
            let code = to_256(rgb);
            assert!(code >= 16);
        }
        assert_eq!(to_256((0, 0, 0)), 16);
        assert_eq!(to_256((255, 255, 255)), 231);
    }

    #[test]
    fn plain_mode_emits_no_escapes() {
        assert!(fg(ColorMode::Plain, palette::LAVENDER).is_empty());
        assert!(bg(ColorMode::Plain, palette::CANVAS).is_empty());
    }

    #[test]
    fn truecolor_and_256_emit_expected_sequences() {
        assert_eq!(fg(ColorMode::TrueColor, (1, 2, 3)), "\x1b[38;2;1;2;3m");
        assert!(fg(ColorMode::Ansi256, palette::EMERALD).starts_with("\x1b[38;5;"));
        assert!(fg(ColorMode::Ansi16, palette::CORAL).starts_with("\x1b["));
    }

    #[test]
    fn display_width_ignores_sgr() {
        let styled = format!(
            "{}recon{}",
            fg(ColorMode::TrueColor, palette::EMERALD),
            RESET
        );
        assert_eq!(display_width(&styled), 5);
        assert_eq!(strip_ansi(&styled), "recon");
    }

    #[test]
    fn fit_clamps_to_width_and_keeps_reset() {
        let styled = format!(
            "{}abcdefghij{}",
            fg(ColorMode::TrueColor, palette::SKY),
            RESET
        );
        let fitted = fit(&styled, 5);
        assert_eq!(display_width(&fitted), 5);
        assert!(fitted.ends_with(RESET));
        assert_eq!(display_width(&fit("abc", 10)), 3);
        assert!(fit("abc", 0).is_empty());
    }

    #[test]
    fn fractional_bar_splits_cells() {
        assert_eq!(bar_cells(10, 0.0), (0, None));
        assert_eq!(bar_cells(10, 1.0), (10, None));
        let (full, partial) = bar_cells(10, 0.25);
        assert_eq!(full, 2);
        assert_eq!(partial, Some('▅'));
        assert_eq!(bar_cells(0, 0.5), (0, None));
    }

    #[test]
    fn gradient_endpoints_are_exact() {
        assert_eq!(progress_gradient(0.0), palette::VIOLET_DEEP);
        assert_eq!(progress_gradient(1.0), palette::ICE);
    }

    #[test]
    fn pad_reaches_exact_width() {
        assert_eq!(display_width(&pad_to("ab", 6)), 6);
        assert_eq!(display_width(&pad_to("abcdefgh", 4)), 4);
    }

    #[test]
    fn banner_gradient_endpoints_and_midpoint_are_exact() {
        assert_eq!(banner_gradient(0.0), palette::ICE);
        assert_eq!(banner_gradient(0.5), palette::LAVENDER);
        assert_eq!(banner_gradient(1.0), palette::VIOLET_DEEP);
        assert_eq!(banner_gradient(-1.0), palette::ICE);
        assert_eq!(banner_gradient(2.0), palette::VIOLET_DEEP);
    }

    #[test]
    fn checker_dither_alternates_by_cell_parity() {
        let top = palette::ICE;
        let bottom = palette::LAVENDER;
        assert_eq!(checker_dither(top, bottom, 0, 0), top);
        assert_eq!(checker_dither(top, bottom, 1, 0), bottom);
        assert_eq!(checker_dither(top, bottom, 1, 1), top);
        assert_eq!(checker_dither(top, bottom, 2, 1), bottom);
    }

    #[test]
    fn palette_v2_tokens_keep_the_track_recessed() {
        let luminance = |c: Rgb| u32::from(c.0) + u32::from(c.1) + u32::from(c.2);
        assert!(
            luminance(palette::TRACK) < luminance(palette::SLATE),
            "empty rail must sit below tree slate"
        );
        assert!(
            luminance(palette::CARD_BORDER) > luminance(palette::SLATE),
            "card border must stay visible on the card fill"
        );
        assert_ne!(palette::WATERMARK, palette::TEXT_MUTED);
        assert_ne!(palette::SPARK, palette::EMERALD);
    }

    #[test]
    fn osc_opt_in_parses_truthy_and_falsy_values() {
        assert!(!osc_enabled_from(None));
        assert!(!osc_enabled_from(Some("   ")));
        assert!(!osc_enabled_from(Some("0")));
        assert!(!osc_enabled_from(Some("false")));
        assert!(!osc_enabled_from(Some("OFF")));
        assert!(!osc_enabled_from(Some("no")));
        assert!(osc_enabled_from(Some("1")));
        assert!(osc_enabled_from(Some("true")));
        assert!(osc_enabled_from(Some("yes")));
    }

    #[test]
    fn osc_sequences_close_with_string_terminator() {
        assert_eq!(osc11_background(palette::CANVAS), "\x1b]11;#09090d\x1b\\");
        assert_eq!(osc11_reset(), "\x1b]110;\x1b\\");
    }

    #[test]
    fn center_line_centers_and_pads_to_exact_width() {
        let centered = center_line("ab", 10);
        assert_eq!(display_width(&centered), 10);
        assert_eq!(centered, "    ab    ");
        let odd = center_line("ab", 9);
        assert_eq!(display_width(&odd), 9);
        assert_eq!(odd, "   ab    ");
    }

    #[test]
    fn center_line_clamps_overwide_input() {
        let centered = center_line("abcdefghij", 4);
        assert_eq!(display_width(&centered), 4);
        assert!(centered.ends_with(RESET));
        assert_eq!(display_width(&center_line("abc", 0)), 0);
    }

    #[test]
    fn center_line_preserves_sgr_and_plain_purity() {
        let styled = format!(
            "{}hi{}",
            fg(ColorMode::TrueColor, palette::LAVENDER),
            RESET
        );
        let centered = center_line(&styled, 8);
        assert_eq!(display_width(&centered), 8);
        assert!(centered.contains(&fg(ColorMode::TrueColor, palette::LAVENDER)));
        let plain = center_line(&strip_ansi(&styled), 8);
        assert!(!plain.contains('\x1b'));
        assert_eq!(display_width(&plain), 8);
    }

    #[test]
    fn clear_screen_homes_cursor_and_respects_plain() {
        assert_eq!(clear_screen(ColorMode::TrueColor), "\x1b[2J\x1b[H");
        assert_eq!(clear_screen(ColorMode::Ansi256), "\x1b[2J\x1b[H");
        assert_eq!(clear_screen(ColorMode::Plain), "");
    }

    #[test]
    fn clear_scrollback_includes_erase_history_and_respects_plain() {
        assert_eq!(clear_scrollback(ColorMode::TrueColor), "\x1b[2J\x1b[3J\x1b[H");
        assert_eq!(clear_scrollback(ColorMode::Plain), "");
    }
}
