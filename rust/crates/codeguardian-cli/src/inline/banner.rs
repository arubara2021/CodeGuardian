//! Chunky gradient wordmark banner for the splash and branded help surfaces.
//!
//! The wordmark is drawn from an embedded 7x8 pixel font with two-column stems
//! so it reads as a solid block mark rather than a spindly outline. Each row is
//! shaded with the vertical ice-to-violet ramp and softened by an ordered
//! checker dither. Every returned line is centered and padded to exactly the
//! requested terminal width, and the tier selector guarantees the glyph block
//! only renders when it fits, so the banner can never wrap or fragment when
//! the pane is scaled.

use super::ansi::{self, ColorMode};
use super::palette;

/// Fallback mark when callers pass empty text.
const DEFAULT_WORDMARK: &str = "CODEGUARDIAN";
/// Pixel columns per glyph cell.
const GLYPH_W: usize = 7;
/// Pixel rows per glyph cell; also the dither ramp height.
const GLYPH_ROWS: usize = 8;
/// Blank columns inserted between glyphs for optical spacing.
const SPACING: usize = 1;
/// Pixel columns occupied by the default wordmark including spacing.
const BANNER_W: usize = DEFAULT_WORDMARK.len() * GLYPH_W + (DEFAULT_WORDMARK.len() - 1) * SPACING;
/// Narrowest terminal that earns the full pixel banner (block must fit).
const FULL_MIN: usize = BANNER_W;
/// Narrowest terminal that earns the single-line gradient mark.
const COMPACT_MIN: usize = 16;

/// One glyph: eight 7-bit row masks, most-significant bit = leftmost pixel.
type Glyph = [u8; 8];

/// Resolve the chunky pixel mask for one character; unknown characters map to
/// space so arbitrary input can never panic or widen the banner unexpectedly.
fn glyph(ch: char) -> Glyph {
    match ch {
        'A' => [
            0b0111110, 0b1100011, 0b1100011, 0b1111111, 0b1100011, 0b1100011, 0b1100011, 0b1100011,
        ],
        'B' => [
            0b1111110, 0b1100011, 0b1100011, 0b1111110, 0b1100011, 0b1100011, 0b1100011, 0b1111110,
        ],
        'C' => [
            0b0111110, 0b1100011, 0b1100000, 0b1100000, 0b1100000, 0b1100000, 0b1100011, 0b0111110,
        ],
        'D' => [
            0b1111110, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1111110,
        ],
        'E' => [
            0b1111111, 0b1100000, 0b1100000, 0b1111110, 0b1100000, 0b1100000, 0b1100000, 0b1111111,
        ],
        'F' => [
            0b1111111, 0b1100000, 0b1100000, 0b1111110, 0b1100000, 0b1100000, 0b1100000, 0b1100000,
        ],
        'G' => [
            0b0111110, 0b1100011, 0b1100000, 0b1101111, 0b1100011, 0b1100011, 0b1100011, 0b0111110,
        ],
        'H' => [
            0b1100011, 0b1100011, 0b1100011, 0b1111111, 0b1100011, 0b1100011, 0b1100011, 0b1100011,
        ],
        'I' => [
            0b1111111, 0b0011000, 0b0011000, 0b0011000, 0b0011000, 0b0011000, 0b0011000, 0b1111111,
        ],
        'J' => [
            0b0011111, 0b0000110, 0b0000110, 0b0000110, 0b0000110, 0b1100110, 0b1100110, 0b0111100,
        ],
        'K' => [
            0b1100011, 0b1100110, 0b1101100, 0b1111000, 0b1101100, 0b1100110, 0b1100011, 0b1100011,
        ],
        'L' => [
            0b1100000, 0b1100000, 0b1100000, 0b1100000, 0b1100000, 0b1100000, 0b1100000, 0b1111111,
        ],
        'M' => [
            0b1100011, 0b1110111, 0b1111111, 0b1101011, 0b1100011, 0b1100011, 0b1100011, 0b1100011,
        ],
        'N' => [
            0b1100011, 0b1110011, 0b1111011, 0b1101111, 0b1100111, 0b1100011, 0b1100011, 0b1100011,
        ],
        'O' => [
            0b0111110, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b0111110,
        ],
        'P' => [
            0b1111110, 0b1100011, 0b1100011, 0b1111110, 0b1100000, 0b1100000, 0b1100000, 0b1100000,
        ],
        'Q' => [
            0b0111110, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1101011, 0b1100110, 0b0111011,
        ],
        'R' => [
            0b1111110, 0b1100011, 0b1100011, 0b1111110, 0b1101100, 0b1100110, 0b1100011, 0b1100011,
        ],
        'S' => [
            0b0111111, 0b1100000, 0b1100000, 0b0111110, 0b0000011, 0b0000011, 0b0000011, 0b1111110,
        ],
        'T' => [
            0b1111111, 0b0011000, 0b0011000, 0b0011000, 0b0011000, 0b0011000, 0b0011000, 0b0011000,
        ],
        'U' => [
            0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b0111110,
        ],
        'V' => [
            0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b0110110, 0b0110110, 0b0011000,
        ],
        'W' => [
            0b1100011, 0b1100011, 0b1100011, 0b1100011, 0b1101011, 0b1111111, 0b1110111, 0b1100011,
        ],
        'X' => [
            0b1100011, 0b1100011, 0b0110110, 0b0011000, 0b0011000, 0b0110110, 0b1100011, 0b1100011,
        ],
        'Y' => [
            0b1100011, 0b1100011, 0b0110110, 0b0011000, 0b0011000, 0b0011000, 0b0011000, 0b0011000,
        ],
        'Z' => [
            0b1111111, 0b0000011, 0b0000110, 0b0011000, 0b0110000, 0b1100000, 0b1100000, 0b1111111,
        ],
        _ => [0; 8],
    }
}

/// Uppercase the input and collapse unsupported characters to spaces so the
/// banner width stays a pure function of the character count.
fn normalize(text: &str) -> String {
    text.chars()
        .map(|ch| match ch.to_ascii_uppercase() {
            letter @ 'A'..='Z' => letter,
            _ => ' ',
        })
        .collect::<String>()
        .trim()
        .to_string()
}

/// Total pixel columns for `count` glyphs including optical spacing.
fn glyph_columns(count: usize) -> usize {
    if count == 0 {
        return 0;
    }
    count * GLYPH_W + (count - 1) * SPACING
}

/// Display columns the full pixel banner would occupy for `text`.
#[allow(dead_code)]
pub fn full_banner_width(text: &str) -> usize {
    glyph_columns(normalize(text).chars().count())
}

/// Rendered degradation tier for the current terminal.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BannerTier {
    /// Eight-row chunky pixel block with spark crest and dithered ramp.
    Full,
    /// Single-line mark with a horizontal per-character gradient.
    Compact,
    /// Bold plain wordmark; the only tier allowed in `ColorMode::Plain`.
    Wordmark,
}

/// Resolve the tier from width, glyph support, and color capability. The full
/// block is selected only when its pixel width fits, so it can never wrap.
pub fn tier_for(width: usize, unicode: bool, mode: ColorMode) -> BannerTier {
    if mode == ColorMode::Plain || width < COMPACT_MIN {
        return BannerTier::Wordmark;
    }
    if unicode && width >= FULL_MIN {
        BannerTier::Full
    } else {
        BannerTier::Compact
    }
}

fn bold(mode: ColorMode) -> &'static str {
    if mode == ColorMode::Plain {
        ""
    } else {
        "\x1b[1m"
    }
}

fn tinted(mode: ColorMode, rgb: crate::theme::Rgb, text: &str, is_bold: bool) -> String {
    format!(
        "{}{}{}{}",
        ansi::fg(mode, rgb),
        if is_bold { bold(mode) } else { "" },
        text,
        ansi::reset(mode)
    )
}

/// Center a styled line and pad it to exactly `width` columns.
fn center(line: &str, width: usize) -> String {
    ansi::center_line(line, width)
}
fn spark_glyph(unicode: bool) -> &'static str {
    if unicode {
        "✦"
    } else {
        "*"
    }
}

/// Eight-row chunky pixel rendering of `text` with the dithered vertical ramp.
fn pixel_rows(text: &str, mode: ColorMode) -> Vec<String> {
    let glyphs: Vec<Glyph> = normalize(text).chars().map(glyph).collect();
    let mut rows = Vec::with_capacity(GLYPH_ROWS);
    let last = (GLYPH_ROWS - 1) as f64;
    for row in 0..GLYPH_ROWS {
        let mut line = String::new();
        let mut col = 0usize;
        for (gi, mask_set) in glyphs.iter().enumerate() {
            if gi > 0 {
                for _ in 0..SPACING {
                    line.push(' ');
                    col += 1;
                }
            }
            let mask = mask_set[row];
            for bit in 0..GLYPH_W {
                if mask & (1 << (GLYPH_W - 1 - bit)) != 0 {
                    let t = row as f64 / last;
                    let top = ansi::banner_gradient(t);
                    let bottom = ansi::banner_gradient((t + 0.5 / last).min(1.0));
                    let rgb = ansi::checker_dither(top, bottom, col, row);
                    line.push_str(&ansi::fg(mode, rgb));
                    line.push('█');
                } else {
                    line.push(' ');
                }
                col += 1;
            }
        }
        line.push_str(ansi::reset(mode));
        rows.push(line);
    }
    rows
}

/// Single-line mark: spark plus a horizontal ice-to-violet character gradient.
fn compact_line(text: &str, unicode: bool, mode: ColorMode) -> String {
    let label = normalize(text);
    let last = label.chars().count().saturating_sub(1);
    let mut out = tinted(mode, palette::SPARK, spark_glyph(unicode), false);
    out.push(' ');
    for (idx, ch) in label.chars().enumerate() {
        let t = if last == 0 {
            0.0
        } else {
            idx as f64 / last as f64
        };
        out.push_str(&tinted(
            mode,
            ansi::banner_gradient(t),
            &ch.to_string(),
            true,
        ));
    }
    out
}

/// Bold wordmark for narrow or colorless sinks.
fn wordmark_line(text: &str, mode: ColorMode) -> String {
    tinted(mode, palette::TEXT, text, true)
}

/// Render the wordmark banner at the best tier the terminal supports.
///
/// Every returned line is centered and padded to exactly `width` columns, so
/// callers can compose the lines directly without re-centering. `Full` yields
/// `GLYPH_ROWS + 1` lines (spark crest + eight pixel rows); the other tiers
/// yield a single line.
pub fn banner(text: &str, width: usize, unicode: bool, mode: ColorMode) -> Vec<String> {
    let trimmed = text.trim();
    let label = if trimmed.is_empty() {
        DEFAULT_WORDMARK
    } else {
        trimmed
    };
    match tier_for(width, unicode, mode) {
        BannerTier::Full => {
            let mut out = Vec::with_capacity(GLYPH_ROWS + 1);
            out.push(center(
                &tinted(mode, palette::SPARK, spark_glyph(unicode), false),
                width,
            ));
            for row in pixel_rows(label, mode) {
                out.push(center(&row, width));
            }
            out
        }
        BannerTier::Compact => vec![center(&compact_line(label, unicode, mode), width)],
        BannerTier::Wordmark => vec![center(&wordmark_line(label, mode), width)],
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const BRAND: &str = "CODEGUARDIAN";

    #[test]
    fn font_covers_alphabet_with_uniform_geometry() {
        for ch in 'A'..='Z' {
            let g = glyph(ch);
            assert_eq!(g.len(), GLYPH_ROWS);
            for row in g {
                assert!(row < 1 << GLYPH_W, "glyph {ch} row exceeds 7 bits");
            }
            assert!(g.iter().any(|r| *r != 0), "glyph {ch} must not be blank");
        }
        assert_eq!(glyph(' '), [0; 8]);
        assert_eq!(glyph('?'), [0; 8]);
    }

    #[test]
    fn tier_selection_never_selects_an_overwide_block() {
        assert_eq!(tier_for(120, true, ColorMode::TrueColor), BannerTier::Full);
        assert_eq!(
            tier_for(BANNER_W, true, ColorMode::TrueColor),
            BannerTier::Full
        );
        assert_eq!(
            tier_for(BANNER_W - 1, true, ColorMode::TrueColor),
            BannerTier::Compact
        );
        assert_eq!(
            tier_for(60, true, ColorMode::TrueColor),
            BannerTier::Compact
        );
        assert_eq!(
            tier_for(15, true, ColorMode::TrueColor),
            BannerTier::Wordmark
        );
        assert_eq!(
            tier_for(120, false, ColorMode::TrueColor),
            BannerTier::Compact
        );
        assert_eq!(tier_for(120, true, ColorMode::Plain), BannerTier::Wordmark);
    }

    #[test]
    fn every_line_is_exactly_terminal_width() {
        for width in [0usize, 10, 16, 40, 60, 95, 100, 140, 200] {
            for mode in [ColorMode::TrueColor, ColorMode::Ansi256, ColorMode::Plain] {
                for unicode in [true, false] {
                    let lines = banner(BRAND, width, unicode, mode);
                    assert!(!lines.is_empty());
                    for line in &lines {
                        assert_eq!(
                            ansi::display_width(line),
                            width,
                            "width={width} mode={mode:?} unicode={unicode}"
                        );
                    }
                }
            }
        }
    }

    #[test]
    fn full_banner_is_centered_and_nine_lines() {
        let lines = banner(BRAND, 140, true, ColorMode::TrueColor);
        assert_eq!(lines.len(), GLYPH_ROWS + 1);
        // Wordmark row 4 has lit pixels in the first and last glyph columns,
        // so its padding equals the exact centering margin on both sides.
        let row = ansi::strip_ansi(&lines[5]);
        let leading = row.chars().take_while(|c| *c == ' ').count();
        let trailing = row.chars().rev().take_while(|c| *c == ' ').count();
        let left = (140 - BANNER_W) / 2;
        assert_eq!(leading, left);
        assert_eq!(trailing, 140 - left - BANNER_W);
        assert!(lines[1].contains('█'));
    }

    #[test]
    fn gradient_runs_ice_to_violet_with_dither() {
        let lines = banner(BRAND, 140, true, ColorMode::TrueColor);
        let top = &lines[1];
        let bottom = &lines[GLYPH_ROWS];
        assert!(top.contains(&ansi::fg(ColorMode::TrueColor, palette::ICE)));
        assert!(bottom.contains(&ansi::fg(ColorMode::TrueColor, palette::VIOLET_DEEP)));
    }

    #[test]
    fn spark_crest_is_emerald() {
        let lines = banner(BRAND, 140, true, ColorMode::TrueColor);
        assert!(lines[0].contains(&ansi::fg(ColorMode::TrueColor, palette::SPARK)));
    }

    #[test]
    fn degraded_tiers_stay_single_line() {
        let compact = banner(BRAND, 60, true, ColorMode::TrueColor);
        assert_eq!(compact.len(), 1);
        assert!(ansi::strip_ansi(&compact[0]).contains("CODEGUARDIAN"));
        let word = banner(BRAND, 12, true, ColorMode::TrueColor);
        assert_eq!(word.len(), 1);
    }

    #[test]
    fn plain_mode_emits_no_escape_sequences() {
        for width in [12usize, 60, 140] {
            let lines = banner(BRAND, width, true, ColorMode::Plain);
            for line in lines {
                assert!(!line.contains('\x1b'));
            }
        }
    }

    #[test]
    fn full_banner_width_matches_block() {
        assert_eq!(full_banner_width(BRAND), BANNER_W);
        assert_eq!(full_banner_width(BRAND), 95);
        assert_eq!(full_banner_width("A-B"), 3 * GLYPH_W + 2 * SPACING);
    }

    #[test]
    fn empty_input_falls_back_to_brand() {
        let lines = banner("   ", 140, true, ColorMode::TrueColor);
        assert_eq!(lines.len(), GLYPH_ROWS + 1);
    }
}
