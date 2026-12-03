//! Single source of truth for color and style across the CodeGuardian CLI.
//!
//! Every RGB literal used by the terminal surfaces is declared here once.
//! Widgets, the brand banner, and the emblem import these tokens rather than
//! inventing their own, so a palette revision is a one-file change. The module
//! contains no rendering logic beyond pure color math and depends only on
//! `ratatui` and the standard library.

use ratatui::style::{Color, Modifier, Style};

/// A 24-bit RGB triple.
pub type Rgb = (u8, u8, u8);

/// Full-frame terminal background.
pub const BG_CANVAS: Rgb = (0, 0, 0);
/// Card, modal, and code-well fill.
pub const BG_ELEVATED: Rgb = (12, 12, 20);
/// Selected row and active pill fill.
pub const BG_SELECTION: Rgb = (26, 24, 41);
/// Hairline dividers and unfocused borders.
pub const BORDER_SUBTLE: Rgb = (38, 38, 58);
/// Focused pane border and active modal frame.
pub const BORDER_FOCUS: Rgb = (196, 181, 253);
/// Headings, active names, and code text.
pub const FG_PRIMARY: Rgb = (255, 255, 255);
/// Summaries and descriptions.
pub const FG_SECONDARY: Rgb = (203, 213, 225);
/// Timestamps, idle slots, and hint labels.
pub const FG_MUTED: Rgb = (100, 116, 139);
/// Active indicator, spinner, and selection accent.
pub const ACCENT_PURPLE: Rgb = (196, 181, 253);
/// Progress fill, group bracket, and audit seal accent.
pub const ACCENT_BLUE: Rgb = (147, 197, 253);
/// Verified pass badges and added diff lines.
pub const STATUS_PASS: Rgb = (167, 243, 208);
/// Review band and needs-input interrupts.
pub const STATUS_WARN: Rgb = (253, 230, 138);
/// Block band, failed verifiers, and deleted diff lines.
pub const STATUS_FAIL: Rgb = (252, 165, 165);

/// Left ribbon edge stop for the woven emblem.
pub const PURPLE_EDGE: Rgb = (42, 35, 80);
/// Left ribbon body stop for the woven emblem.
pub const PURPLE_BODY: Rgb = (109, 91, 208);
/// Left ribbon core stop for the woven emblem.
pub const PURPLE_CORE: Rgb = (196, 181, 253);
/// Right ribbon edge stop for the woven emblem.
pub const BLUE_EDGE: Rgb = (27, 42, 74);
/// Right ribbon body stop for the woven emblem.
pub const BLUE_BODY: Rgb = (79, 127, 217);
/// Right ribbon core stop for the woven emblem.
pub const BLUE_CORE: Rgb = (147, 197, 253);
/// Under-crossing shadow gap for the woven emblem.
pub const WEAVE_SHADOW: Rgb = (5, 3, 14);

/// Convert an RGB triple into a ratatui color.
#[inline]
pub fn to_color(rgb: Rgb) -> Color {
    Color::Rgb(rgb.0, rgb.1, rgb.2)
}

/// Clamp a floating-point channel value into the 0..=255 byte range.
#[inline]
pub fn clamp_byte(value: f64) -> u8 {
    value.round().clamp(0.0, 255.0) as u8
}

/// Hermite smoothstep interpolation between two edges.
#[inline]
pub fn smoothstep(edge0: f64, edge1: f64, x: f64) -> f64 {
    if (edge1 - edge0).abs() < f64::EPSILON {
        return if x >= edge1 { 1.0 } else { 0.0 };
    }
    let t = ((x - edge0) / (edge1 - edge0)).clamp(0.0, 1.0);
    t * t * (3.0 - 2.0 * t)
}

#[inline]
fn srgb_to_linear(channel: u8) -> f64 {
    (f64::from(channel) / 255.0).powf(2.2)
}

#[inline]
fn linear_to_srgb(channel: f64) -> u8 {
    clamp_byte(channel.clamp(0.0, 1.0).powf(1.0 / 2.2) * 255.0)
}

/// Blend two colors in linear light using a gamma-2.2 transfer function.
///
/// Blending in linear light keeps gradients smooth and avoids the muddy
/// midpoints that naive sRGB interpolation produces.
#[inline]
pub fn lerp_linear(a: Rgb, b: Rgb, t: f64) -> Rgb {
    let t = t.clamp(0.0, 1.0);
    (
        linear_to_srgb(srgb_to_linear(a.0) + (srgb_to_linear(b.0) - srgb_to_linear(a.0)) * t),
        linear_to_srgb(srgb_to_linear(a.1) + (srgb_to_linear(b.1) - srgb_to_linear(a.1)) * t),
        linear_to_srgb(srgb_to_linear(a.2) + (srgb_to_linear(b.2) - srgb_to_linear(a.2)) * t),
    )
}

/// Full-frame canvas background style.
pub fn canvas() -> Style {
    Style::default().bg(to_color(BG_CANVAS))
}

/// Elevated card background style.
pub fn elevated() -> Style {
    Style::default().bg(to_color(BG_ELEVATED))
}

/// Selected row background style.
pub fn selection() -> Style {
    Style::default().bg(to_color(BG_SELECTION))
}

/// Hairline divider style.
pub fn hairline() -> Style {
    Style::default().fg(to_color(BORDER_SUBTLE))
}

/// Focused border style.
pub fn focus_border() -> Style {
    Style::default().fg(to_color(BORDER_FOCUS))
}

/// Compact status or label chip.
pub fn pill(fg: Rgb, bg: Rgb) -> Style {
    Style::default()
        .fg(to_color(fg))
        .bg(to_color(bg))
        .add_modifier(Modifier::BOLD)
}

/// Elevated well with a subtle border.
pub fn card() -> Style {
    Style::default()
        .fg(to_color(FG_SECONDARY))
        .bg(to_color(BG_ELEVATED))
}

/// Keyboard hint chip.
pub fn keycap() -> Style {
    Style::default()
        .fg(to_color(FG_PRIMARY))
        .bg(to_color(BG_SELECTION))
        .add_modifier(Modifier::BOLD)
}

/// Muted keyboard-hint text.
pub fn hint() -> Style {
    Style::default().fg(to_color(FG_MUTED))
}

/// Primary bold heading.
pub fn heading() -> Style {
    Style::default()
        .fg(to_color(FG_PRIMARY))
        .add_modifier(Modifier::BOLD)
}

/// Secondary descriptive text.
pub fn subtext() -> Style {
    Style::default().fg(to_color(FG_SECONDARY))
}

/// Muted tertiary text.
pub fn muted() -> Style {
    Style::default().fg(to_color(FG_MUTED))
}

/// Lifecycle status buckets used by the status mapping.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Status {
    Pass,
    Warn,
    Fail,
    Idle,
    Running,
}

/// Autonomy posture buckets used by the posture mapping.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Posture {
    Audit,
    Sandbox,
    Swarm,
}

/// Blast-radius risk bands used by the band mapping.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Band {
    Proceed,
    Review,
    Block,
}

/// Map a lifecycle status to its semantic color.
pub fn status_color(status: Status) -> Rgb {
    match status {
        Status::Pass => STATUS_PASS,
        Status::Warn => STATUS_WARN,
        Status::Fail => STATUS_FAIL,
        Status::Idle => FG_MUTED,
        Status::Running => ACCENT_PURPLE,
    }
}

/// Map an autonomy posture to its accent color.
pub fn posture_color(posture: Posture) -> Rgb {
    match posture {
        Posture::Audit => ACCENT_PURPLE,
        Posture::Sandbox => ACCENT_BLUE,
        Posture::Swarm => STATUS_WARN,
    }
}

/// Map a blast-radius band to its semantic color.
pub fn band_color(band: Band) -> Rgb {
    match band {
        Band::Proceed => ACCENT_BLUE,
        Band::Review => STATUS_WARN,
        Band::Block => STATUS_FAIL,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn relative_luminance(rgb: Rgb) -> f64 {
        fn channel(value: u8) -> f64 {
            let c = f64::from(value) / 255.0;
            if c <= 0.03928 {
                c / 12.92
            } else {
                ((c + 0.055) / 1.055).powf(2.4)
            }
        }
        0.2126 * channel(rgb.0) + 0.7152 * channel(rgb.1) + 0.0722 * channel(rgb.2)
    }

    fn contrast_ratio(a: Rgb, b: Rgb) -> f64 {
        let la = relative_luminance(a);
        let lb = relative_luminance(b);
        let (hi, lo) = if la >= lb { (la, lb) } else { (lb, la) };
        (hi + 0.05) / (lo + 0.05)
    }

    #[test]
    fn palette_contrast() {
        assert!(contrast_ratio(FG_PRIMARY, BG_CANVAS) >= 7.0);
        assert!(contrast_ratio(FG_SECONDARY, BG_CANVAS) >= 7.0);
        assert!(contrast_ratio(FG_MUTED, BG_CANVAS) >= 4.0);
        assert!(contrast_ratio(FG_PRIMARY, BG_ELEVATED) >= 7.0);
        assert!(contrast_ratio(ACCENT_PURPLE, BG_CANVAS) >= 4.5);
        assert!(contrast_ratio(ACCENT_BLUE, BG_CANVAS) >= 4.5);
    }

    #[test]
    fn lerp_linear_endpoints() {
        let a = (10_u8, 20, 30);
        let b = (200_u8, 150, 90);
        assert_eq!(lerp_linear(a, b, 0.0), a);
        assert_eq!(lerp_linear(a, b, 1.0), b);
        assert_eq!(lerp_linear(a, b, -1.0), a);
        assert_eq!(lerp_linear(a, b, 2.0), b);
    }

    #[test]
    fn lerp_linear_midpoint_stays_in_gamut() {
        let mid = lerp_linear(PURPLE_BODY, BLUE_BODY, 0.5);
        assert!(mid.0 > 0 && mid.1 > 0 && mid.2 > 0);
        let quarter = lerp_linear((0, 0, 0), (255, 255, 255), 0.25);
        assert!(quarter.0 > 64, "linear-light blend should brighten early");
    }

    #[test]
    fn smoothstep_is_monotonic_and_bounded() {
        assert_eq!(smoothstep(0.0, 1.0, -1.0), 0.0);
        assert_eq!(smoothstep(0.0, 1.0, 2.0), 1.0);
        let mut prev = 0.0;
        for step in 0..=20 {
            let value = smoothstep(0.0, 1.0, f64::from(step) / 20.0);
            assert!(value >= prev);
            assert!((0.0..=1.0).contains(&value));
            prev = value;
        }
        assert_eq!(smoothstep(1.0, 1.0, 0.5), 0.0);
        assert_eq!(smoothstep(1.0, 1.0, 1.5), 1.0);
    }

    #[test]
    fn clamp_byte_saturates() {
        assert_eq!(clamp_byte(-5.0), 0);
        assert_eq!(clamp_byte(300.0), 255);
        assert_eq!(clamp_byte(127.5), 128);
    }

    #[test]
    fn status_posture_band_mappings_return_distinct_hues() {
        let statuses = [
            status_color(Status::Pass),
            status_color(Status::Warn),
            status_color(Status::Fail),
            status_color(Status::Idle),
            status_color(Status::Running),
        ];
        for i in 0..statuses.len() {
            for j in (i + 1)..statuses.len() {
                assert_ne!(statuses[i], statuses[j]);
            }
        }

        let postures = [
            posture_color(Posture::Audit),
            posture_color(Posture::Sandbox),
            posture_color(Posture::Swarm),
        ];
        assert_ne!(postures[0], postures[1]);
        assert_ne!(postures[1], postures[2]);
        assert_ne!(postures[0], postures[2]);

        let bands = [
            band_color(Band::Proceed),
            band_color(Band::Review),
            band_color(Band::Block),
        ];
        assert_ne!(bands[0], bands[1]);
        assert_ne!(bands[1], bands[2]);
        assert_ne!(bands[0], bands[2]);
    }

    #[test]
    fn style_constructors_set_expected_channels() {
        assert_eq!(canvas().bg, Some(to_color(BG_CANVAS)));
        assert_eq!(elevated().bg, Some(to_color(BG_ELEVATED)));
        assert_eq!(selection().bg, Some(to_color(BG_SELECTION)));
        assert_eq!(hairline().fg, Some(to_color(BORDER_SUBTLE)));
        assert_eq!(focus_border().fg, Some(to_color(BORDER_FOCUS)));
        assert_eq!(keycap().bg, Some(to_color(BG_SELECTION)));
        assert_eq!(heading().fg, Some(to_color(FG_PRIMARY)));
        assert_eq!(subtext().fg, Some(to_color(FG_SECONDARY)));
        assert_eq!(muted().fg, Some(to_color(FG_MUTED)));
        assert_eq!(hint().fg, Some(to_color(FG_MUTED)));
        assert_eq!(
            pill(FG_PRIMARY, BG_SELECTION).fg,
            Some(to_color(FG_PRIMARY))
        );
        assert_eq!(card().bg, Some(to_color(BG_ELEVATED)));
    }
}
