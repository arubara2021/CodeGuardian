//! Branded static splash and structured help composer for the top-level CLI.
//!
//! On an interactive TTY the splash paints a viewport-height obsidian canvas:
//! the centered gradient wordmark, a centered tagline, hairline rules, a
//! responsive command grid built from clap introspection, a compact global
//! options table, and a centered footer hint. Every emitted line is clamped to
//! exactly the terminal width so the surface can never wrap or fragment when
//! the pane is scaled. On a non-TTY or `Plain` sink, `plain_help` returns the
//! same information hierarchy with no escape sequences for pipes and scripts.

use clap::Command;

use super::ansi::{self, ColorMode};
use super::banner;
use super::palette;
use crate::theme::Rgb;

/// Tagline printed beneath the wordmark.
const TAGLINE: &str = "Local agentic code analysis and remediation control plane.";
/// Footer hint shown at the bottom of the splash.
const FOOTER_HINT: &str = "Run `cg <command> --help` for command-specific options.";
/// Minimum terminal width that earns the two-column command grid.
const TWO_COLUMN_MIN_WIDTH: usize = 80;
/// Maximum global-option summary rows shown in the splash.
const MAX_GLOBAL_OPTIONS: usize = 6;

/// Icon for deterministic analysis subcommands.
const ICON_ANALYSIS: &str = "◆";
/// Icon for lifecycle and control subcommands.
const ICON_CONTROL: &str = "▲";
/// Icon for inspection and reporting subcommands.
const ICON_INSPECT: &str = "●";
/// ASCII fallback for every glyph when unicode is unavailable.
const ICON_ASCII: &str = "-";

/// Categorize a subcommand so the grid icon conveys purpose at a glance.
/// Unknown names fall through to the inspect bucket rather than panicking.
fn icon_for(name: &str, unicode: bool) -> &'static str {
    if !unicode {
        return ICON_ASCII;
    }
    match name {
        "recon" | "blast" | "verify" | "check" | "audit" => ICON_ANALYSIS,
        "run" | "swarm" | "resume" | "pause" | "daemon" | "config" | "tui" => ICON_CONTROL,
        _ => ICON_INSPECT,
    }
}

/// Tint for a subcommand icon based on its category.
fn icon_tint(name: &str) -> Rgb {
    match name {
        "recon" | "blast" | "verify" | "check" | "audit" => palette::EMERALD,
        "run" | "swarm" | "resume" | "pause" | "daemon" | "config" | "tui" => palette::LAVENDER,
        _ => palette::SKY,
    }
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

fn dim_paint(mode: ColorMode, text: &str) -> String {
    paint(mode, palette::TEXT_DIM, text)
}

fn muted_paint(mode: ColorMode, text: &str) -> String {
    paint(mode, palette::TEXT_MUTED, text)
}

/// Center a styled fragment and pad it to exactly `width` columns.
fn center(text: String, width: usize) -> String {
    ansi::center_line(&text, width)
}
/// Clip plain text to a visible-column budget without emitting escapes.
fn clip_plain(text: &str, budget: usize, unicode: bool) -> String {
    if budget == 0 {
        return String::new();
    }
    let chars: Vec<char> = text.chars().collect();
    if chars.len() <= budget {
        return text.to_string();
    }
    let mut out: String = chars.into_iter().take(budget.saturating_sub(1)).collect();
    out.push(if unicode { '…' } else { '.' });
    out
}

/// Resolved geometry for one splash composition pass.
#[derive(Debug, Clone, Copy)]
struct Layout {
    width: usize,
    unicode: bool,
    mode: ColorMode,
    interior: usize,
    gutter: usize,
    column: usize,
    two_columns: bool,
}

impl Layout {
    fn new(width: usize, unicode: bool, mode: ColorMode) -> Self {
        let interior = width.saturating_sub(2);
        let two_columns = width >= TWO_COLUMN_MIN_WIDTH;
        let gutter = if two_columns { 4 } else { 0 };
        let column = if two_columns {
            interior.saturating_sub(gutter) / 2
        } else {
            interior
        };
        Self {
            width,
            unicode,
            mode,
            interior,
            gutter,
            column,
            two_columns,
        }
    }
}

/// One visible subcommand's renderable metadata.
#[derive(Debug, Clone)]
struct SubcommandEntry {
    name: String,
    aliases: Vec<String>,
    about: String,
}

/// Collect visible subcommands in clap declaration order.
fn subcommand_rows(cmd: &Command) -> Vec<SubcommandEntry> {
    cmd.get_subcommands()
        .filter(|sub| !sub.is_hide_set())
        .map(|sub| SubcommandEntry {
            name: sub.get_name().to_string(),
            aliases: sub.get_visible_aliases().map(str::to_string).collect(),
            about: sub.get_about().map(|a| a.to_string()).unwrap_or_default(),
        })
        .collect()
}

/// Render one subcommand cell clamped to `column` columns.
fn subcommand_cell(entry: &SubcommandEntry, layout: Layout) -> String {
    let mode = layout.mode;
    let mut left = paint(
        mode,
        icon_tint(&entry.name),
        icon_for(&entry.name, layout.unicode),
    );
    left.push(' ');
    left.push_str(bold(mode));
    left.push_str(&paint(mode, palette::TEXT, &entry.name));
    left.push_str(ansi::reset(mode));
    if let Some(alias) = entry.aliases.first() {
        left.push(' ');
        left.push_str(&muted_paint(mode, &format!("[{alias}]")));
    }
    let connector = if layout.unicode { " — " } else { " - " };
    let left_w = ansi::display_width(&left) + ansi::display_width(connector);
    let budget = layout.column.saturating_sub(left_w);
    let about = clip_plain(&entry.about, budget, layout.unicode);
    let mut cell = left;
    cell.push_str(&dim_paint(mode, connector));
    cell.push_str(&dim_paint(mode, &about));
    ansi::pad_to(&ansi::fit(&cell, layout.column), layout.column)
}

/// Compose the command grid as width-clamped rows, one or two columns wide.
fn command_grid(cmd: &Command, layout: Layout) -> Vec<String> {
    let entries = subcommand_rows(cmd);
    if entries.is_empty() {
        return Vec::new();
    }
    let mut lines = Vec::with_capacity(entries.len().div_ceil(2));
    if layout.two_columns {
        let mut iter = entries.iter();
        while let Some(left) = iter.next() {
            let left_cell = subcommand_cell(left, layout);
            let right_cell = iter
                .next()
                .map(|right| subcommand_cell(right, layout))
                .unwrap_or_else(|| ansi::pad_to("", layout.column));
            let mut line = String::from(" ");
            line.push_str(&left_cell);
            line.push_str(&" ".repeat(layout.gutter));
            line.push_str(&right_cell);
            lines.push(ansi::pad_to(&line, layout.width));
        }
    } else {
        for entry in &entries {
            let mut line = String::from(" ");
            line.push_str(&subcommand_cell(entry, layout));
            lines.push(ansi::pad_to(&line, layout.width));
        }
    }
    lines
}

/// Curated global-option summary rows (branding surface, not a reference manual).
fn global_option_rows() -> Vec<(&'static str, &'static str)> {
    vec![
        ("--repo", "Workspace root (defaults to current directory)"),
        ("--host / --port", "Daemon bind address"),
        (
            "--no-daemon",
            "Run in-process without the background daemon",
        ),
        ("--no-live", "Append plain lines instead of live updating"),
        (
            "--json / --sarif / -q",
            "Machine-readable or minimal output",
        ),
        ("--window-size", "Visible stage cards in sliding viewport"),
    ]
}

fn global_options_block(layout: Layout) -> Vec<String> {
    let mut lines = Vec::with_capacity(MAX_GLOBAL_OPTIONS + 1);
    let heading = format!(
        "  {}{}",
        bold(layout.mode),
        paint(layout.mode, palette::TEXT, "Global options")
    );
    lines.push(ansi::pad_to(&heading, layout.width));
    for (flag, about) in global_option_rows().iter().take(MAX_GLOBAL_OPTIONS) {
        let mut line = String::from("    ");
        line.push_str(&paint(layout.mode, palette::LAVENDER, flag));
        let used = 4 + flag.chars().count() + 2;
        let budget = layout.width.saturating_sub(used);
        line.push_str("  ");
        line.push_str(&dim_paint(
            layout.mode,
            &clip_plain(about, budget, layout.unicode),
        ));
        lines.push(ansi::pad_to(&line, layout.width));
    }
    lines
}

fn hairline(layout: Layout) -> String {
    let glyph = if layout.unicode { "─" } else { "-" };
    let mut line = String::from(" ");
    line.push_str(&paint(
        layout.mode,
        palette::SLATE,
        &glyph.repeat(layout.interior),
    ));
    line.push(' ');
    ansi::pad_to(&line, layout.width)
}

/// Compose the splash as width-clamped lines, vertically centered when it fits.
///
/// When the content is taller than the viewport the full content is returned
/// (no truncation) so help never loses commands on short terminals; it simply
/// scrolls. Every line is exactly `width` columns in all cases.
pub fn compose(
    cmd: &Command,
    width: usize,
    height: usize,
    unicode: bool,
    mode: ColorMode,
) -> Vec<String> {
    let width = width.max(20);
    let layout = Layout::new(width, unicode, mode);
    let blank = String::new();

    let mut body: Vec<String> = Vec::new();
    // banner() already returns centered, width-padded lines.
    body.extend(banner::banner("CODEGUARDIAN", width, unicode, mode));
    body.push(blank.clone());
    body.push(center(paint(mode, palette::TEXT, TAGLINE), width));
    body.push(blank.clone());
    body.push(hairline(layout));
    body.push(blank.clone());
    body.extend(command_grid(cmd, layout));
    body.push(blank.clone());
    body.push(hairline(layout));
    body.push(blank.clone());
    body.extend(global_options_block(layout));
    body.push(blank.clone());
    body.push(center(muted_paint(mode, FOOTER_HINT), width));

    let content = body.len();
    let mut frame: Vec<String> = Vec::new();
    if height > content {
        let top = (height - content) / 2;
        for _ in 0..top {
            frame.push(blank.clone());
        }
        frame.extend(body);
        while frame.len() < height {
            frame.push(blank.clone());
        }
    } else {
        frame = body;
    }
    frame
        .into_iter()
        .map(|line| ansi::paint_canvas(&ansi::pad_to(&line, width), width, mode))
        .collect()
}

/// Render the composed splash as a single string ready for stdout.
///
/// The OSC 11 background repaint and its reset are gated behind
/// `CODEGUARDIAN_OSC_THEME` inside the ansi helpers, so the emulator profile is
/// only mutated when the operator opts in.
pub fn render(
    cmd: &Command,
    width: usize,
    height: usize,
    unicode: bool,
    mode: ColorMode,
) -> String {
    let mut out = String::new();
    out.push_str(&ansi::themed_background(palette::CANVAS));
    out.push_str(ansi::clear_screen(mode));
    if mode != ColorMode::Plain {
        out.push_str(ansi::hide_cursor());
    }
    for line in compose(cmd, width, height, unicode, mode) {
        out.push_str(&line);
        out.push('\n');
    }
    if mode != ColorMode::Plain {
        out.push_str(ansi::show_cursor());
    }
    out.push_str(&ansi::themed_background_reset());
    out
}

/// Non-TTY fallback: structured help without any escape sequences.
pub fn plain_help(cmd: &Command) -> String {
    let mut out = String::new();
    out.push_str("codeguardian");
    if let Some(version) = cmd.get_version() {
        out.push_str(&format!(" v{version}"));
    }
    out.push_str("\n\n");
    out.push_str(TAGLINE);
    out.push_str("\n\nCommands:\n");
    let name_width = cmd
        .get_subcommands()
        .filter(|s| !s.is_hide_set())
        .map(|s| s.get_name().len())
        .max()
        .unwrap_or(8);
    for sub in cmd.get_subcommands().filter(|s| !s.is_hide_set()) {
        let name = sub.get_name();
        let about = sub.get_about().map(|a| a.to_string()).unwrap_or_default();
        let aliases: Vec<&str> = sub.get_visible_aliases().collect();
        let alias_chip = if aliases.is_empty() {
            String::new()
        } else {
            format!(" [{}]", aliases.join(", "))
        };
        out.push_str(&format!(
            "  {:<width$}{alias_chip}  {about}\n",
            name,
            width = name_width
        ));
    }
    out.push('\n');
    out.push_str("Global options:\n");
    for (flag, about) in global_option_rows() {
        out.push_str(&format!("  {flag:<20} {about}\n"));
    }
    out.push('\n');
    out.push_str(FOOTER_HINT);
    out.push('\n');
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cli::Cli;
    use clap::CommandFactory;

    fn command() -> Command {
        Cli::command()
    }

    #[test]
    fn compose_clamps_every_line_to_width() {
        let cmd = command();
        for width in [20usize, 40, 60, 80, 100, 140, 200] {
            for mode in [ColorMode::TrueColor, ColorMode::Ansi256, ColorMode::Plain] {
                for unicode in [true, false] {
                    let lines = compose(&cmd, width, 40, unicode, mode);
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
    fn compose_centers_within_tall_viewport() {
        let cmd = command();
        let lines = compose(&cmd, 120, 60, true, ColorMode::TrueColor);
        assert_eq!(lines.len(), 60);
    }

    #[test]
    fn short_viewport_keeps_all_commands() {
        let cmd = command();
        let lines = compose(&cmd, 120, 10, true, ColorMode::Plain);
        let joined = lines.join("\n");
        for sub in cmd.get_subcommands().filter(|s| !s.is_hide_set()) {
            assert!(
                joined.contains(sub.get_name()),
                "missing {}",
                sub.get_name()
            );
        }
    }

    #[test]
    fn two_column_grid_is_more_compact() {
        let cmd = command();
        let wide = command_grid(&cmd, Layout::new(120, true, ColorMode::Plain));
        let narrow = command_grid(&cmd, Layout::new(60, true, ColorMode::Plain));
        assert!(wide.len() < narrow.len());
    }

    #[test]
    fn plain_mode_emits_no_escape_sequences() {
        let cmd = command();
        for line in compose(&cmd, 100, 40, true, ColorMode::Plain) {
            assert!(!line.contains('\x1b'));
        }
        assert!(!plain_help(&cmd).contains('\x1b'));
    }

    #[test]
    fn plain_help_lists_visible_subcommands_only() {
        let cmd = command();
        let text = plain_help(&cmd);
        assert!(text.contains("run"));
        assert!(text.contains("blast"));
        assert!(text.contains("daemon"));
        let hidden = command().mut_subcommand("run", |c| c.hide(true));
        assert!(!plain_help(&hidden).contains("\n  run "));
    }

    #[test]
    fn render_wraps_cursor_controls() {
        let cmd = command();
        let output = render(&cmd, 100, 40, true, ColorMode::TrueColor);
        assert!(output.contains(ansi::hide_cursor()));
        assert!(output.contains(ansi::show_cursor()));
    }

    #[test]
    fn banner_is_present_and_centered() {
        let cmd = command();
        let lines = compose(&cmd, 140, 60, true, ColorMode::TrueColor);
        assert!(lines.iter().any(|l| l.contains('█')));
        assert!(lines
            .iter()
            .any(|l| l.contains(&ansi::fg(ColorMode::TrueColor, palette::SPARK))));
    }

    #[test]
    fn global_options_block_is_bounded() {
        let block = global_options_block(Layout::new(120, true, ColorMode::TrueColor));
        assert!(block.len() <= MAX_GLOBAL_OPTIONS + 1);
    }
}
