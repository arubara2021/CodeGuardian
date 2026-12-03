//! Elevated inline diff card for the terminal stream.
//!
//! Parses a bounded unified-diff excerpt and renders it as a compact card on
//! the elevated fill with a hairline border, a right-aligned line-number
//! gutter, and emerald/coral change signs. Repository text is untrusted: every
//! control character is stripped before it can reach the terminal, and no
//! value is invented — line numbers appear only when a hunk header supplied
//! them, and a clipped excerpt says so.

use super::ansi::{self, ColorMode};
use super::palette;
use super::rows::Style;
use crate::theme::Rgb;

/// Maximum diff body lines rendered inside one card.
#[allow(dead_code)]
pub const MAX_CARD_LINES: usize = 12;
/// Narrowest interior that still renders a readable card.
const MIN_CARD_WIDTH: usize = 16;
/// Upper bound on parsed input so a large patch cannot dominate memory.
const MAX_SCAN_BYTES: usize = 256 * 1024;
/// Line-number gutter bounds.
const GUTTER_MIN: usize = 3;
const GUTTER_MAX: usize = 6;

/// Role of one unified-diff body line.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DiffKind {
    Context,
    Added,
    Removed,
}

impl DiffKind {
    fn sign(self) -> &'static str {
        match self {
            Self::Context => " ",
            Self::Added => "+",
            Self::Removed => "-",
        }
    }

    fn tint(self) -> Rgb {
        match self {
            Self::Context => palette::TEXT_DIM,
            Self::Added => palette::EMERALD,
            Self::Removed => palette::CORAL,
        }
    }
}

/// One parsed diff body line with its source coordinates when known.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DiffLine {
    pub kind: DiffKind,
    pub old_line: Option<u32>,
    pub new_line: Option<u32>,
    pub text: String,
}

/// A bounded, renderable slice of a unified diff.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct DiffExcerpt {
    pub file: Option<String>,
    pub lines: Vec<DiffLine>,
    pub truncated: bool,
    pub omitted: usize,
}

impl DiffExcerpt {
    /// Count of added lines in the retained excerpt.
    pub fn added(&self) -> usize {
        self.lines
            .iter()
            .filter(|l| l.kind == DiffKind::Added)
            .count()
    }

    /// Count of removed lines in the retained excerpt.
    pub fn removed(&self) -> usize {
        self.lines
            .iter()
            .filter(|l| l.kind == DiffKind::Removed)
            .count()
    }

    pub fn is_empty(&self) -> bool {
        self.lines.is_empty()
    }
}

fn bold(mode: ColorMode) -> &'static str {
    if mode == ColorMode::Plain {
        ""
    } else {
        "\x1b[1m"
    }
}

fn unbold(mode: ColorMode) -> &'static str {
    if mode == ColorMode::Plain {
        ""
    } else {
        "\x1b[22m"
    }
}

/// Neutralize untrusted repository text: expand tabs, drop control characters.
fn sanitize(text: &str) -> String {
    text.replace('\t', "    ")
        .chars()
        .filter(|c| !c.is_control())
        .collect()
}

/// Clip plain text to `budget` columns without emitting escape sequences.
fn clip(text: &str, budget: usize, unicode: bool) -> String {
    if budget == 0 {
        return String::new();
    }
    let count = text.chars().count();
    if count <= budget {
        return text.to_string();
    }
    let mut out: String = text.chars().take(budget - 1).collect();
    out.push(if unicode { '…' } else { '.' });
    out
}

fn leading_number(spec: &str) -> u32 {
    spec.split(',')
        .next()
        .unwrap_or("1")
        .trim()
        .parse()
        .unwrap_or(1)
}

/// Read the `(old_start, new_start)` pair from a `@@ -a,b +c,d @@` header.
fn parse_hunk(header: &str) -> Option<(u32, u32)> {
    let rest = header.strip_prefix("@@")?;
    let end = rest.find("@@")?;
    let mut old = None;
    let mut new = None;
    for token in rest[..end].split_whitespace() {
        if let Some(spec) = token.strip_prefix('-') {
            old = Some(leading_number(spec));
        } else if let Some(spec) = token.strip_prefix('+') {
            new = Some(leading_number(spec));
        }
    }
    Some((old?, new?))
}

fn is_meta(line: &str) -> bool {
    const PREFIXES: [&str; 8] = [
        "diff --git",
        "index ",
        "new file mode",
        "deleted file mode",
        "similarity index",
        "rename ",
        "Binary files",
        "\\ No newline",
    ];
    PREFIXES.iter().any(|p| line.starts_with(p))
}

/// Parse a unified diff into at most `max_lines` renderable body lines.
///
/// Hunk headers drive line numbering; metadata rows are dropped. When no hunk
/// header is present the coordinates stay `None` rather than being guessed.
pub fn parse_excerpt(diff: &str, max_lines: usize) -> DiffExcerpt {
    let mut end = MAX_SCAN_BYTES.min(diff.len());
    while end > 0 && !diff.is_char_boundary(end) {
        end -= 1;
    }
    let scanned = &diff[..end];
    let clipped = end < diff.len();

    let mut file = None;
    let mut body: Vec<DiffLine> = Vec::new();
    let mut old_no = 0_u32;
    let mut new_no = 0_u32;
    let mut numbered = false;

    for raw in scanned.lines() {
        let line = raw.trim_end_matches('\r');
        if line.starts_with("@@") {
            if let Some((old, new)) = parse_hunk(line) {
                old_no = old;
                new_no = new;
                numbered = true;
            }
            continue;
        }
        if let Some(path) = line.strip_prefix("+++ ") {
            let trimmed = path.trim();
            let cleaned = trimmed.strip_prefix("b/").unwrap_or(trimmed);
            if !cleaned.is_empty() && cleaned != "/dev/null" {
                file = Some(cleaned.to_string());
            }
            continue;
        }
        if line.starts_with("--- ") || is_meta(line) {
            continue;
        }
        if let Some(text) = line.strip_prefix('+') {
            body.push(DiffLine {
                kind: DiffKind::Added,
                old_line: None,
                new_line: numbered.then_some(new_no),
                text: sanitize(text),
            });
            new_no += 1;
        } else if let Some(text) = line.strip_prefix('-') {
            body.push(DiffLine {
                kind: DiffKind::Removed,
                old_line: numbered.then_some(old_no),
                new_line: None,
                text: sanitize(text),
            });
            old_no += 1;
        } else {
            let text = line.strip_prefix(' ').unwrap_or(line);
            body.push(DiffLine {
                kind: DiffKind::Context,
                old_line: numbered.then_some(old_no),
                new_line: numbered.then_some(new_no),
                text: sanitize(text),
            });
            old_no += 1;
            new_no += 1;
        }
    }

    let total = body.len();
    let keep = max_lines.max(1).min(total);
    let omitted = total.saturating_sub(keep);
    body.truncate(keep);
    DiffExcerpt {
        file,
        lines: body,
        truncated: omitted > 0 || clipped,
        omitted,
    }
}

fn gutter_for(line: &DiffLine) -> Option<u32> {
    match line.kind {
        DiffKind::Removed => line.old_line,
        _ => line.new_line.or(line.old_line),
    }
}

fn gutter_width(lines: &[DiffLine]) -> usize {
    let widest = lines
        .iter()
        .filter_map(gutter_for)
        .map(|n| n.to_string().len())
        .max()
        .unwrap_or(GUTTER_MIN);
    widest.clamp(GUTTER_MIN, GUTTER_MAX)
}

/// Render the elevated card, or an empty vector when it cannot fit.
pub fn card(excerpt: &DiffExcerpt, prefix: &str, style: Style) -> Vec<String> {
    if excerpt.is_empty() {
        return Vec::new();
    }
    let mode = style.mode;
    let prefix_w = ansi::display_width(prefix);
    let available = style.width.saturating_sub(prefix_w);
    if available < MIN_CARD_WIDTH {
        return Vec::new();
    }

    let inner = available - 2;
    let content_w = inner.saturating_sub(2);
    let gutter = gutter_width(&excerpt.lines);
    let text_budget = content_w.saturating_sub(gutter + 3);
    if text_budget < 4 {
        return Vec::new();
    }

    let (tl, tr, bl, br, h, v) = if style.unicode {
        ("╭", "╮", "╰", "╯", "─", "│")
    } else {
        ("+", "+", "+", "+", "-", "|")
    };

    let mut out = Vec::with_capacity(excerpt.lines.len() + 3);
    let mut top = ansi::fg(mode, palette::SLATE);
    top.push_str(prefix);
    top.push_str(tl);
    top.push_str(&h.repeat(inner));
    top.push_str(tr);
    top.push_str(ansi::reset(mode));
    out.push(ansi::pad_to(&top, style.width));

    for line in &excerpt.lines {
        let number = gutter_for(line)
            .map(|n| format!("{n:>gutter$}"))
            .unwrap_or_else(|| " ".repeat(gutter));
        let text = clip(&line.text, text_budget, style.unicode);
        let used = gutter + 3 + text.chars().count();
        let pad = content_w.saturating_sub(used);

        let mut row = ansi::bg(mode, palette::CARD);
        row.push_str(&ansi::fg(mode, palette::SLATE));
        row.push_str(prefix);
        row.push_str(v);
        row.push(' ');
        row.push_str(&ansi::fg(mode, palette::TEXT_MUTED));
        row.push_str(&number);
        row.push(' ');
        row.push_str(&ansi::fg(mode, line.kind.tint()));
        row.push_str(bold(mode));
        row.push_str(line.kind.sign());
        row.push_str(unbold(mode));
        row.push(' ');
        row.push_str(&ansi::fg(mode, line.kind.tint()));
        row.push_str(&text);
        row.push_str(&" ".repeat(pad));
        row.push(' ');
        row.push_str(&ansi::fg(mode, palette::SLATE));
        row.push_str(v);
        row.push_str(ansi::reset(mode));
        out.push(ansi::pad_to(&row, style.width));
    }

    if excerpt.truncated {
        let note = if excerpt.omitted > 0 {
            format!("… {} more line(s)", excerpt.omitted)
        } else {
            "… more lines".to_string()
        };
        let note = clip(&note, content_w, style.unicode);
        let pad = content_w.saturating_sub(note.chars().count());
        let mut row = ansi::bg(mode, palette::CARD);
        row.push_str(&ansi::fg(mode, palette::SLATE));
        row.push_str(prefix);
        row.push_str(v);
        row.push(' ');
        row.push_str(&ansi::fg(mode, palette::TEXT_MUTED));
        row.push_str(&note);
        row.push_str(&" ".repeat(pad));
        row.push(' ');
        row.push_str(&ansi::fg(mode, palette::SLATE));
        row.push_str(v);
        row.push_str(ansi::reset(mode));
        out.push(ansi::pad_to(&row, style.width));
    }

    let mut bottom = ansi::fg(mode, palette::SLATE);
    bottom.push_str(prefix);
    bottom.push_str(bl);
    bottom.push_str(&h.repeat(inner));
    bottom.push_str(br);
    bottom.push_str(ansi::reset(mode));
    out.push(ansi::pad_to(&bottom, style.width));
    out
}

/// Single-line degraded form used when the terminal is too narrow for a card.
pub fn fallback_summary(excerpt: &DiffExcerpt, prefix: &str, style: Style) -> Option<String> {
    if excerpt.is_empty() {
        return None;
    }
    let mode = style.mode;
    let mut row = ansi::fg(mode, palette::SLATE);
    row.push_str(prefix);
    row.push_str(&ansi::fg(mode, palette::EMERALD));
    row.push_str(&format!("+{}", excerpt.added()));
    row.push(' ');
    row.push_str(&ansi::fg(mode, palette::CORAL));
    row.push_str(&format!("-{}", excerpt.removed()));
    if let Some(file) = excerpt.file.as_deref() {
        row.push_str(&ansi::fg(mode, palette::TEXT_MUTED));
        row.push_str(&format!("  {file}"));
    }
    row.push_str(ansi::reset(mode));
    Some(ansi::pad_to(&ansi::fit(&row, style.width), style.width))
}

/// Render the card, falling back to a one-line summary on narrow terminals.
pub fn render(excerpt: &DiffExcerpt, prefix: &str, style: Style) -> Vec<String> {
    let boxed = card(excerpt, prefix, style);
    if !boxed.is_empty() {
        return boxed;
    }
    fallback_summary(excerpt, prefix, style)
        .map(|line| vec![line])
        .unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE: &str = concat!(
        "diff --git a/src/rpc.rs b/src/rpc.rs\n",
        "index 1111111..2222222 100644\n",
        "--- a/src/rpc.rs\n",
        "+++ b/src/rpc.rs\n",
        "@@ -142,3 +142,3 @@ impl Stream {\n",
        "-    let mut guard = self.rx.lock().await;\n",
        "+    let guard = Arc::clone(&self.rx).lock_owned().await;\n",
        "     guard.next().await\n",
    );

    fn style(width: usize, mode: ColorMode) -> Style {
        Style::new(mode, true, width, 0)
    }

    #[test]
    fn parses_metadata_hunk_and_signs() {
        let excerpt = parse_excerpt(SAMPLE, MAX_CARD_LINES);
        assert_eq!(excerpt.file.as_deref(), Some("src/rpc.rs"));
        assert_eq!(excerpt.lines.len(), 3);
        assert_eq!(excerpt.lines[0].kind, DiffKind::Removed);
        assert_eq!(excerpt.lines[0].old_line, Some(142));
        assert_eq!(excerpt.lines[1].kind, DiffKind::Added);
        assert_eq!(excerpt.lines[1].new_line, Some(142));
        assert_eq!(excerpt.lines[2].kind, DiffKind::Context);
        assert_eq!(excerpt.lines[2].new_line, Some(143));
        assert!(!excerpt.truncated);
        assert_eq!(excerpt.added(), 1);
        assert_eq!(excerpt.removed(), 1);
    }

    #[test]
    fn missing_hunk_leaves_coordinates_unknown() {
        let excerpt = parse_excerpt("+added\n-removed\n", MAX_CARD_LINES);
        assert_eq!(excerpt.lines[0].new_line, None);
        assert_eq!(excerpt.lines[1].old_line, None);
    }

    #[test]
    fn bounding_reports_omitted_lines() {
        let excerpt = parse_excerpt(SAMPLE, 1);
        assert_eq!(excerpt.lines.len(), 1);
        assert!(excerpt.truncated);
        assert_eq!(excerpt.omitted, 2);
    }

    #[test]
    fn control_characters_are_stripped() {
        let excerpt = parse_excerpt("@@ -1,1 +1,1 @@\n+\x1b[31mred\ttab\n", 4);
        assert!(!excerpt.lines[0].text.contains('\x1b'));
        assert!(!excerpt.lines[0].text.contains('\t'));
        assert!(excerpt.lines[0].text.contains("    "));
    }

    #[test]
    fn card_lines_match_terminal_width() {
        let excerpt = parse_excerpt(SAMPLE, MAX_CARD_LINES);
        for width in [40usize, 60, 80, 120] {
            for line in render(&excerpt, "│  ", style(width, ColorMode::TrueColor)) {
                assert_eq!(ansi::display_width(&line), width);
            }
        }
    }

    #[test]
    fn plain_card_contains_no_escape_sequences() {
        let excerpt = parse_excerpt(SAMPLE, MAX_CARD_LINES);
        let lines = card(&excerpt, "   ", style(80, ColorMode::Plain));
        assert!(!lines.is_empty());
        for line in lines {
            assert!(!line.contains('\x1b'));
        }
    }

    #[test]
    fn narrow_terminal_degrades_to_summary() {
        let excerpt = parse_excerpt(SAMPLE, MAX_CARD_LINES);
        let narrow = style(14, ColorMode::Plain);
        assert!(card(&excerpt, "   ", narrow).is_empty());
        let lines = render(&excerpt, "   ", narrow);
        assert_eq!(lines.len(), 1);
        assert_eq!(ansi::display_width(&lines[0]), 14);
        assert!(lines[0].contains("+1"));
        assert!(lines[0].contains("-1"));
    }

    #[test]
    fn empty_excerpt_renders_nothing() {
        let empty = DiffExcerpt::default();
        assert!(render(&empty, "   ", style(80, ColorMode::Plain)).is_empty());
        assert!(fallback_summary(&empty, "   ", style(80, ColorMode::Plain)).is_none());
    }

    #[test]
    fn truncation_note_is_rendered_inside_the_card() {
        let excerpt = parse_excerpt(SAMPLE, 1);
        let text = card(&excerpt, "   ", style(80, ColorMode::Plain)).join("\n");
        assert!(text.contains("2 more line(s)"));
    }
}
