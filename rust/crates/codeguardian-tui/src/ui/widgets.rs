//! Composite Ratatui widgets for the CodeGuardian terminal control plane.
//!
//! Implements the top telemetry bar, grouped `SwarmTreeWidget` with `Throbber`,
//! `BudgetAuditCard`, `ActivityStreamWidget` (`ScrollView`), `DiffViewerWidget`
//! (`OnceLock`-cached `syntect` highlighter), `BlastRadiusWidget`, keybind footer,
//! and centered modal overlays (`NewRunModalWidget`, `RunSwitcherWidget`,
//! `InterruptModalWidget`).

use std::sync::OnceLock;

use ratatui::layout::{Constraint, Direction, Layout, Rect, Size};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span, Text};
use ratatui::widgets::{Block, Borders, Clear, Gauge, List, ListItem, ListState, Paragraph, Wrap};
use ratatui::Frame;
use serde_json::Value;
use syntect::easy::HighlightLines;
use syntect::highlighting::{Style as SyntectStyle, ThemeSet};
use syntect::parsing::SyntaxSet;
use throbber_widgets_tui::{Throbber, WhichUse, BRAILLE_SIX};
use tui_scrollview::ScrollView;

use crate::app::{App, ConnectionState, InspectorTab, NewRunField, SwarmSection};
use crate::ui::theme::Theme;

struct SyntectCache {
    syntax_set: SyntaxSet,
    theme_set: ThemeSet,
}

static SYNTECT_CACHE: OnceLock<SyntectCache> = OnceLock::new();

fn syntect_cache() -> &'static SyntectCache {
    SYNTECT_CACHE.get_or_init(|| SyntectCache {
        syntax_set: SyntaxSet::load_defaults_newlines(),
        theme_set: ThemeSet::load_defaults(),
    })
}

/// Top 3-row telemetry header showing brand, active run ID, status pill, and inspector tabs.
pub struct HeaderBarWidget;

impl HeaderBarWidget {
    pub fn render(frame: &mut Frame<'_>, area: Rect, app: &App, theme: &Theme) {
        let block = Block::default()
            .borders(Borders::ALL)
            .border_type(theme.border_type())
            .border_style(theme.border_subtle_style())
            .style(theme.elevated_style());
        let inner = block.inner(area);
        frame.render_widget(block, area);

        if inner.width == 0 || inner.height == 0 {
            return;
        }

        let chunks = Layout::default()
            .direction(Direction::Horizontal)
            .constraints([Constraint::Percentage(55), Constraint::Percentage(45)])
            .split(inner);

        let run_label = app.active_run_id.as_deref().unwrap_or("no-active-run");
        let status_label = app
            .projection
            .as_ref()
            .map(|p| p.status.as_str())
            .unwrap_or("idle");
        let conn_dot = match &app.connection {
            ConnectionState::Connected { .. } => {
                Span::styled("●", Style::default().fg(theme.status_pass))
            }
            ConnectionState::Connecting | ConnectionState::Reconnecting { .. } => {
                Span::styled("◐", Style::default().fg(theme.status_warn))
            }
            ConnectionState::Disconnected { .. } => {
                Span::styled("○", Style::default().fg(theme.status_fail))
            }
        };

        let left_line = Line::from(vec![
            Span::styled(" ◆ CODEGUARDIAN ", theme.accent_primary_style()),
            Span::styled("│ ", theme.text_muted_style()),
            conn_dot,
            Span::styled(format!(" {} ", run_label), theme.text_primary_style()),
            Span::styled(
                format!(" {} ", status_label.to_ascii_uppercase()),
                theme.badge_style(status_label),
            ),
        ]);
        frame.render_widget(Paragraph::new(left_line), chunks[0]);

        let tabs = [
            InspectorTab::Stream,
            InspectorTab::Diff,
            InspectorTab::BlastRadius,
        ];
        let mut tab_spans = Vec::with_capacity(tabs.len() * 2);
        for (idx, tab) in tabs.iter().enumerate() {
            if idx > 0 {
                tab_spans.push(Span::styled("  ", theme.text_muted_style()));
            }
            let label = format!("[{}] {}", tab.hotkey(), tab.title());
            if app.active_tab == *tab {
                tab_spans.push(Span::styled(
                    format!(" {} ", label),
                    Style::default()
                        .fg(theme.bg_canvas)
                        .bg(theme.accent_primary)
                        .add_modifier(Modifier::BOLD),
                ));
            } else {
                tab_spans.push(Span::styled(label, theme.text_secondary_style()));
            }
        }
        let right_para =
            Paragraph::new(Line::from(tab_spans)).alignment(ratatui::layout::Alignment::Right);
        frame.render_widget(right_para, chunks[1]);
    }
}

/// Grouped left-rail swarm roster (`NEEDS INPUT` / `WORKING` / `COMPLETED`) with `Throbber`.
pub struct SwarmTreeWidget;

impl SwarmTreeWidget {
    pub fn render(frame: &mut Frame<'_>, area: Rect, app: &mut App, theme: &Theme) {
        let block = Block::default()
            .title(Span::styled(" SWARM ROSTER ", theme.accent_primary_style()))
            .borders(Borders::ALL)
            .border_type(theme.border_type())
            .border_style(theme.border_focus_style())
            .style(theme.elevated_style());

        let items = app.grouped_swarm_items();
        if items.is_empty() {
            let empty = Paragraph::new(vec![
                Line::from(""),
                Line::from(Span::styled(
                    "  No active run attached.",
                    theme.text_secondary_style(),
                )),
                Line::from(Span::styled(
                    "  Press [n] to start a new run",
                    theme.accent_secondary_style(),
                )),
                Line::from(Span::styled(
                    "  or [l] to attach an existing run.",
                    theme.text_muted_style(),
                )),
            ])
            .block(block)
            .wrap(Wrap { trim: false });
            frame.render_widget(empty, area);
            return;
        }

        let inner = block.inner(area);
        frame.render_widget(block, area);

        if inner.width == 0 || inner.height == 0 {
            return;
        }

        let mut list_items: Vec<ListItem<'_>> = Vec::with_capacity(items.len() + 3);
        let mut selected_visual_row: Option<usize> = None;
        let mut current_section: Option<SwarmSection> = None;

        for (idx, item) in items.iter().enumerate() {
            if current_section != Some(item.section) {
                current_section = Some(item.section);
                let section_style = match item.section {
                    SwarmSection::NeedsInput => Style::default()
                        .fg(theme.status_warn)
                        .add_modifier(Modifier::BOLD),
                    SwarmSection::Working => Style::default()
                        .fg(theme.accent_secondary)
                        .add_modifier(Modifier::BOLD),
                    SwarmSection::Completed => theme.text_muted_style(),
                };
                list_items.push(ListItem::new(Line::from(vec![Span::styled(
                    format!(" ▾ {}", item.section.label()),
                    section_style,
                )])));
            }

            if idx == app.selected_slot_index {
                selected_visual_row = Some(list_items.len());
            }

            let connector = if item.is_parallel_child {
                if item.is_last_in_group {
                    "   └─ "
                } else {
                    "   ├─ "
                }
            } else {
                "   • "
            };

            let status_glyph = match item.status.as_str() {
                "completed" | "passed" => "✓",
                "running" => "▶",
                "interrupted" => "!",
                "failed" | "cancelled" => "✕",
                _ => "·",
            };

            let duration_str = item
                .duration_ms
                .map(|ms| format!(" {:.1}s", (ms as f64) / 1000.0))
                .unwrap_or_default();

            let attempt_str = if item.attempt > 1 {
                format!(" #{}", item.attempt)
            } else {
                String::new()
            };

            let line = Line::from(vec![
                Span::styled(connector, theme.text_muted_style()),
                Span::styled(
                    format!("{} ", status_glyph),
                    theme.status_style(&item.status),
                ),
                Span::styled(item.slot_name.clone(), theme.text_primary_style()),
                Span::styled(attempt_str, theme.accent_primary_style()),
                Span::styled(duration_str, theme.text_muted_style()),
            ]);
            list_items.push(ListItem::new(line));
        }

        let mut list_state = ListState::default();
        list_state.select(selected_visual_row);

        let list = List::new(list_items)
            .highlight_style(theme.selected_row_style())
            .highlight_symbol("▸");
        frame.render_stateful_widget(list, inner, &mut list_state);

        let has_working = items.iter().any(|i| i.section == SwarmSection::Working);
        if has_working && inner.width > 4 {
            let spinner_area = Rect {
                x: inner.x + inner.width.saturating_sub(2),
                y: inner.y,
                width: 2,
                height: 1,
            };
            let throbber = Throbber::default()
                .throbber_set(BRAILLE_SIX)
                .use_type(WhichUse::Spin)
                .throbber_style(theme.accent_secondary_style());
            frame.render_stateful_widget(throbber, spinner_area, &mut app.throbber_state);
        }
    }
}

/// Bottom-left card displaying live USD burn, token totals, progress gauge, and audit seal.
pub struct BudgetAuditCard;

impl BudgetAuditCard {
    pub fn render(frame: &mut Frame<'_>, area: Rect, app: &App, theme: &Theme) {
        let block = Block::default()
            .title(Span::styled(
                " BUDGET & INTEGRITY ",
                theme.accent_secondary_style(),
            ))
            .borders(Borders::ALL)
            .border_type(theme.border_type())
            .border_style(theme.border_subtle_style())
            .style(theme.elevated_style());
        let inner = block.inner(area);
        frame.render_widget(block, area);

        if inner.width == 0 || inner.height == 0 {
            return;
        }

        let rows = Layout::default()
            .direction(Direction::Vertical)
            .constraints([
                Constraint::Length(1),
                Constraint::Length(1),
                Constraint::Length(1),
                Constraint::Min(1),
            ])
            .split(inner);

        let (cost_usd, ceiling, in_tok, out_tok, pct) = match &app.projection {
            Some(proj) => (
                proj.cost.total_cost_usd,
                proj.cost.budget_ceiling_usd,
                proj.cost.total_input_tokens,
                proj.cost.total_output_tokens,
                proj.progress.percent,
            ),
            None => (None, None, 0, 0, None),
        };
        // Pending spend is not zero: the daemon reports null until a model
        // call settles, so the card says "pending" rather than inventing $0.
        let spend_text = match (cost_usd, ceiling) {
            (Some(spent), Some(cap)) => format!("${spent:.4} / ${cap:.2}"),
            (Some(spent), None) => format!("${spent:.4}"),
            (None, Some(cap)) => format!("pending / ${cap:.2}"),
            (None, None) => "pending".to_string(),
        };
        let cost_line = Line::from(vec![
            Span::styled(" Spend: ", theme.text_muted_style()),
            Span::styled(spend_text, theme.text_primary_style()),
        ]);
        frame.render_widget(Paragraph::new(cost_line), rows[0]);

        let tok_line = Line::from(vec![
            Span::styled(" Tokens: ", theme.text_muted_style()),
            Span::styled(
                format!("{} in / {} out", in_tok, out_tok),
                theme.text_secondary_style(),
            ),
        ]);
        frame.render_widget(Paragraph::new(tok_line), rows[1]);

        let gauge_fraction = pct.unwrap_or(0.0).clamp(0.0, 100.0);
        let gauge_label = match pct {
            Some(value) => format!("{value:.0}%"),
            None => "estimating".to_string(),
        };
        let gauge = Gauge::default()
            .gauge_style(Style::default().fg(theme.accent_primary).bg(theme.bg_hover))
            .percent(gauge_fraction.round() as u16)
            .label(gauge_label);
        frame.render_widget(gauge, rows[2]);

        let audit_span = match &app.audit_status {
            Some(res) if res.valid => Span::styled(
                format!(" SHA-256 SEALED ({} entries)", res.entries_checked),
                Style::default().fg(theme.status_pass),
            ),
            Some(res) => Span::styled(
                format!(" AUDIT BROKEN AT #{:?}", res.broken_at),
                Style::default().fg(theme.status_fail),
            ),
            None => Span::styled(
                " Audit: press [a] to verify chain",
                theme.text_muted_style(),
            ),
        };
        frame.render_widget(Paragraph::new(Line::from(audit_span)), rows[3]);
    }
}

/// Right-hand Tab 1: scrollable intra-phase activity stream scoped to the selected slot.
pub struct ActivityStreamWidget;

impl ActivityStreamWidget {
    pub fn render(frame: &mut Frame<'_>, area: Rect, app: &mut App, theme: &Theme) {
        let slot_title = app
            .selected_swarm_item()
            .map(|s| format!(" STREAM · {} ", s.slot_name))
            .unwrap_or_else(|| " STREAM · ALL EVENTS ".to_string());

        let block = Block::default()
            .title(Span::styled(slot_title, theme.accent_primary_style()))
            .borders(Borders::ALL)
            .border_type(theme.border_type())
            .border_style(theme.border_subtle_style())
            .style(theme.elevated_style());
        let inner = block.inner(area);
        frame.render_widget(block, area);

        if inner.width == 0 || inner.height == 0 {
            return;
        }

        let events = app.active_slot_events();
        let mut lines: Vec<Line<'_>> = Vec::new();

        if let Some(slot) = app.selected_slot_projection() {
            if let Some(summary) = &slot.summary {
                lines.push(Line::from(vec![
                    Span::styled(" Summary: ", theme.accent_secondary_style()),
                    Span::styled(summary.clone(), theme.text_primary_style()),
                ]));
                lines.push(Line::from(""));
            }
            if let Some(err_code) = &slot.error_code {
                lines.push(Line::from(vec![
                    Span::styled(
                        format!(" Error [{}]: ", err_code),
                        Style::default()
                            .fg(theme.status_fail)
                            .add_modifier(Modifier::BOLD),
                    ),
                    Span::styled(
                        slot.suggested_action
                            .clone()
                            .unwrap_or_else(|| "Inspect logs or press [r] to retry".to_string()),
                        theme.text_secondary_style(),
                    ),
                ]));
                lines.push(Line::from(""));
            }
        }

        if events.is_empty() {
            lines.push(Line::from(Span::styled(
                " Waiting for activity events...",
                theme.text_muted_style(),
            )));
        } else {
            for ev in events {
                let kind_badge = match ev.kind.as_str() {
                    "tool_call" => Span::styled("[TOOL] ", theme.accent_secondary_style()),
                    "thought" | "reasoning" => {
                        Span::styled("[PLAN] ", theme.accent_primary_style())
                    }
                    "error" => Span::styled("[ERR ] ", Style::default().fg(theme.status_fail)),
                    "verify" => Span::styled("[TEST] ", Style::default().fg(theme.status_pass)),
                    _ => Span::styled("[INFO] ", theme.text_muted_style()),
                };
                lines.push(Line::from(vec![
                    Span::styled(format!(" {:>4} ", ev.event_id), theme.text_muted_style()),
                    kind_badge,
                    Span::styled(ev.message.clone(), theme.text_primary_style()),
                ]));
            }
        }

        let content_height = (lines.len() as u16).max(inner.height);
        let content_width = inner.width.saturating_sub(1).max(1);
        let mut scroll_view = ScrollView::new(Size::new(content_width, content_height));
        scroll_view.render_widget(
            Paragraph::new(Text::from(lines)).wrap(Wrap { trim: false }),
            Rect::new(0, 0, content_width, content_height),
        );
        frame.render_stateful_widget(scroll_view, inner, &mut app.stream_scroll);
    }
}

/// Right-hand Tab 2: unified diff viewer powered by `OnceLock`-cached `syntect`.
pub struct DiffViewerWidget;

impl DiffViewerWidget {
    pub fn render(frame: &mut Frame<'_>, area: Rect, app: &mut App, theme: &Theme) {
        let block = Block::default()
            .title(Span::styled(" UNIFIED DIFF ", theme.accent_primary_style()))
            .borders(Borders::ALL)
            .border_type(theme.border_type())
            .border_style(theme.border_subtle_style())
            .style(theme.elevated_style());
        let inner = block.inner(area);
        frame.render_widget(block, area);

        if inner.width == 0 || inner.height == 0 {
            return;
        }

        let diff_text = app
            .projection
            .as_ref()
            .and_then(|p| p.diff.as_deref())
            .unwrap_or("");

        if diff_text.trim().is_empty() {
            let empty = Paragraph::new(Line::from(Span::styled(
                " No unified diff generated for this run yet.",
                theme.text_muted_style(),
            )));
            frame.render_widget(empty, inner);
            return;
        }

        let highlighted_lines = highlight_unified_diff(diff_text, theme);
        let content_height = (highlighted_lines.len() as u16).max(inner.height);
        let content_width = inner.width.saturating_sub(1).max(1);
        let mut scroll_view = ScrollView::new(Size::new(content_width, content_height));
        scroll_view.render_widget(
            Paragraph::new(Text::from(highlighted_lines)),
            Rect::new(0, 0, content_width, content_height),
        );
        frame.render_stateful_widget(scroll_view, inner, &mut app.diff_scroll);
    }
}

fn highlight_unified_diff(diff_text: &str, theme: &Theme) -> Vec<Line<'static>> {
    let cache = syntect_cache();
    let syntax = cache
        .syntax_set
        .find_syntax_by_extension("diff")
        .unwrap_or_else(|| cache.syntax_set.find_syntax_plain_text());
    let syn_theme = cache
        .theme_set
        .themes
        .get("base16-ocean.dark")
        .or_else(|| cache.theme_set.themes.values().next());

    let mut highlighter = syn_theme.map(|t| HighlightLines::new(syntax, t));
    let mut rendered = Vec::new();

    for (idx, raw_line) in diff_text.lines().enumerate() {
        let line_num = Span::styled(format!("{:>4} │ ", idx + 1), theme.text_muted_style());
        let row_bg = if raw_line.starts_with('+') && !raw_line.starts_with("+++") {
            Some(theme.diff_add_bg)
        } else if raw_line.starts_with('-') && !raw_line.starts_with("---") {
            Some(theme.diff_del_bg)
        } else {
            None
        };

        let mut spans = vec![line_num];
        if raw_line.starts_with("@@") {
            spans.push(Span::styled(
                raw_line.to_string(),
                theme.accent_secondary_style(),
            ));
        } else if raw_line.starts_with("+++") || raw_line.starts_with("---") {
            spans.push(Span::styled(
                raw_line.to_string(),
                theme.accent_primary_style(),
            ));
        } else if let Some(hl) = highlighter.as_mut() {
            if let Ok(ranges) = hl.highlight_line(raw_line, &cache.syntax_set) {
                for (st, segment) in ranges {
                    spans.push(Span::styled(
                        segment.to_string(),
                        syntect_to_ratatui_style(st, row_bg),
                    ));
                }
            } else {
                spans.push(Span::styled(
                    raw_line.to_string(),
                    theme.text_primary_style(),
                ));
            }
        } else {
            let mut style = theme.text_primary_style();
            if let Some(bg) = row_bg {
                style = style.bg(bg);
            }
            spans.push(Span::styled(raw_line.to_string(), style));
        }

        rendered.push(Line::from(spans));
    }

    rendered
}

fn syntect_to_ratatui_style(st: SyntectStyle, override_bg: Option<Color>) -> Style {
    let fg = Color::Rgb(st.foreground.r, st.foreground.g, st.foreground.b);
    let mut style = Style::default().fg(fg);
    if let Some(bg) = override_bg {
        style = style.bg(bg);
    }
    style
}

/// Right-hand Tab 3: blast-radius risk score, callers, and contract assertions.
pub struct BlastRadiusWidget;

impl BlastRadiusWidget {
    pub fn render(frame: &mut Frame<'_>, area: Rect, app: &mut App, theme: &Theme) {
        let block = Block::default()
            .title(Span::styled(
                " BLAST RADIUS & CONTRACTS ",
                theme.accent_primary_style(),
            ))
            .borders(Borders::ALL)
            .border_type(theme.border_type())
            .border_style(theme.border_subtle_style())
            .style(theme.elevated_style());
        let inner = block.inner(area);
        frame.render_widget(block, area);

        if inner.width == 0 || inner.height == 0 {
            return;
        }

        let blast = app
            .projection
            .as_ref()
            .and_then(|p| p.blast_radius.as_ref());

        let Some(data) = blast else {
            frame.render_widget(
                Paragraph::new(Line::from(Span::styled(
                    " Blast radius analysis has not completed yet.",
                    theme.text_muted_style(),
                ))),
                inner,
            );
            return;
        };

        let band = data
            .get("band")
            .and_then(Value::as_str)
            .unwrap_or("unknown");
        let score = data
            .get("risk_score")
            .and_then(Value::as_f64)
            .unwrap_or(0.0);

        let mut lines = vec![
            Line::from(vec![
                Span::styled(" Risk Band: ", theme.text_secondary_style()),
                Span::styled(
                    format!(" {} ", band.to_ascii_uppercase()),
                    theme.badge_style(band),
                ),
                Span::styled(
                    format!("  (score: {:.2})", score),
                    theme.text_primary_style(),
                ),
            ]),
            Line::from(""),
        ];

        for (label, key) in [
            ("Direct Callers", "direct_callers"),
            ("Transitive Callers", "transitive_callers"),
            ("Contract Assertions", "contracts"),
        ] {
            lines.push(Line::from(Span::styled(
                format!(" {}:", label),
                theme.accent_secondary_style(),
            )));
            if let Some(arr) = data.get(key).and_then(Value::as_array) {
                if arr.is_empty() {
                    lines.push(Line::from(Span::styled(
                        "   (none)",
                        theme.text_muted_style(),
                    )));
                } else {
                    for entry in arr {
                        let text = entry
                            .as_str()
                            .map(ToString::to_string)
                            .unwrap_or_else(|| entry.to_string());
                        lines.push(Line::from(Span::styled(
                            format!("   • {}", text),
                            theme.text_primary_style(),
                        )));
                    }
                }
            } else {
                lines.push(Line::from(Span::styled(
                    "   (none)",
                    theme.text_muted_style(),
                )));
            }
            lines.push(Line::from(""));
        }

        let content_height = (lines.len() as u16).max(inner.height);
        let content_width = inner.width.saturating_sub(1).max(1);
        let mut scroll_view = ScrollView::new(Size::new(content_width, content_height));
        scroll_view.render_widget(
            Paragraph::new(Text::from(lines)).wrap(Wrap { trim: false }),
            Rect::new(0, 0, content_width, content_height),
        );
        frame.render_stateful_widget(scroll_view, inner, &mut app.blast_scroll);
    }
}

/// Bottom 1-row contextual keybind bar and inline status toast.
pub struct FooterBarWidget;

impl FooterBarWidget {
    pub fn render(frame: &mut Frame<'_>, area: Rect, app: &App, theme: &Theme) {
        if area.width == 0 || area.height == 0 {
            return;
        }

        if let Some((banner, is_err)) = &app.status_banner {
            let style = if *is_err {
                Style::default().fg(theme.status_fail).bg(theme.bg_canvas)
            } else {
                Style::default().fg(theme.status_pass).bg(theme.bg_canvas)
            };
            frame.render_widget(
                Paragraph::new(Line::from(Span::styled(format!(" {}", banner), style))),
                area,
            );
            return;
        }

        let hints = Line::from(vec![
            Span::styled(" [j/k]", theme.accent_primary_style()),
            Span::styled(" Slot ", theme.text_muted_style()),
            Span::styled("[1-3]", theme.accent_primary_style()),
            Span::styled(" Tab ", theme.text_muted_style()),
            Span::styled("[n]", theme.accent_primary_style()),
            Span::styled(" New ", theme.text_muted_style()),
            Span::styled("[l]", theme.accent_primary_style()),
            Span::styled(" Runs ", theme.text_muted_style()),
            Span::styled("[p]", theme.accent_primary_style()),
            Span::styled(" Pause ", theme.text_muted_style()),
            Span::styled("[c/C]", theme.accent_primary_style()),
            Span::styled(" Cancel ", theme.text_muted_style()),
            Span::styled("[r/R]", theme.accent_primary_style()),
            Span::styled(" Retry ", theme.text_muted_style()),
            Span::styled("[a]", theme.accent_primary_style()),
            Span::styled(" Audit ", theme.text_muted_style()),
            Span::styled("[q]", theme.accent_primary_style()),
            Span::styled(" Quit", theme.text_muted_style()),
        ]);
        frame.render_widget(Paragraph::new(hints).style(theme.canvas_style()), area);
    }
}

/// Centered `[n]` New Run modal dialog with `TextArea` inputs.
pub struct NewRunModalWidget;

impl NewRunModalWidget {
    pub fn render(frame: &mut Frame<'_>, area: Rect, app: &mut App, theme: &Theme) {
        frame.render_widget(Clear, area);
        let block = Block::default()
            .title(Span::styled(
                " START NEW RUN ",
                theme.accent_primary_style(),
            ))
            .borders(Borders::ALL)
            .border_type(theme.border_type())
            .border_style(theme.border_focus_style())
            .style(theme.elevated_style());
        let inner = block.inner(area);
        frame.render_widget(block, area);

        if inner.width < 10 || inner.height < 10 {
            return;
        }

        let chunks = Layout::default()
            .direction(Direction::Vertical)
            .constraints([
                Constraint::Length(3),
                Constraint::Length(3),
                Constraint::Min(4),
                Constraint::Length(2),
                Constraint::Length(2),
            ])
            .split(inner);

        render_labeled_textarea(
            frame,
            chunks[0],
            "Repository",
            &mut app.new_run_form.repo,
            app.new_run_form.focused == NewRunField::Repo,
            theme,
        );
        render_labeled_textarea(
            frame,
            chunks[1],
            "Target Path / Symbol",
            &mut app.new_run_form.target,
            app.new_run_form.focused == NewRunField::Target,
            theme,
        );
        render_labeled_textarea(
            frame,
            chunks[2],
            "Directive (Ctrl+Enter to submit)",
            &mut app.new_run_form.directive,
            app.new_run_form.focused == NewRunField::Directive,
            theme,
        );

        let mode_style = if app.new_run_form.focused == NewRunField::Mode {
            theme.accent_primary_style()
        } else {
            theme.text_secondary_style()
        };
        let budget_focused = app.new_run_form.focused == NewRunField::Budget;
        let meta_cols = Layout::default()
            .direction(Direction::Horizontal)
            .constraints([Constraint::Percentage(45), Constraint::Percentage(55)])
            .split(chunks[3]);
        frame.render_widget(
            Paragraph::new(Line::from(vec![
                Span::styled(" Mode [Space]: ", theme.text_muted_style()),
                Span::styled(app.new_run_form.mode.clone(), mode_style),
            ])),
            meta_cols[0],
        );
        let budget_label = if budget_focused {
            "Budget USD*:"
        } else {
            "Budget USD:"
        };
        let budget_text = app.new_run_form.budget_usd.lines().join("");
        frame.render_widget(
            Paragraph::new(Line::from(vec![
                Span::styled(format!(" {} ", budget_label), theme.text_muted_style()),
                Span::styled(
                    if budget_text.is_empty() {
                        "unlimited".to_string()
                    } else {
                        budget_text
                    },
                    if budget_focused {
                        theme.accent_primary_style()
                    } else {
                        theme.text_primary_style()
                    },
                ),
            ])),
            meta_cols[1],
        );

        let footer_line = if let Some(err) = &app.new_run_form.validation_error {
            Line::from(Span::styled(
                format!(" ✕ {}", err),
                Style::default().fg(theme.status_fail),
            ))
        } else {
            Line::from(Span::styled(
                " [Tab] Next Field  [Enter / Ctrl+Enter] Launch  [Esc] Cancel",
                theme.text_muted_style(),
            ))
        };
        frame.render_widget(Paragraph::new(footer_line), chunks[4]);
    }
}

fn render_labeled_textarea(
    frame: &mut Frame<'_>,
    area: Rect,
    title: &str,
    textarea: &mut tui_textarea::TextArea<'static>,
    focused: bool,
    theme: &Theme,
) {
    let border_style = if focused {
        theme.border_focus_style()
    } else {
        theme.border_subtle_style()
    };
    textarea.set_block(
        Block::default()
            .title(Span::styled(format!(" {} ", title), border_style))
            .borders(Borders::ALL)
            .border_type(theme.border_type())
            .border_style(border_style),
    );
    textarea.set_style(theme.text_primary_style());
    frame.render_widget(&*textarea, area);
}

/// Centered `[l]` Run Switcher modal listing active and historical daemon runs.
pub struct RunSwitcherWidget;

impl RunSwitcherWidget {
    pub fn render(frame: &mut Frame<'_>, area: Rect, app: &App, theme: &Theme) {
        frame.render_widget(Clear, area);
        let block = Block::default()
            .title(Span::styled(" SWITCH RUN ", theme.accent_primary_style()))
            .borders(Borders::ALL)
            .border_type(theme.border_type())
            .border_style(theme.border_focus_style())
            .style(theme.elevated_style());
        let inner = block.inner(area);
        frame.render_widget(block, area);

        if inner.width == 0 || inner.height == 0 {
            return;
        }

        if app.available_runs.is_empty() {
            frame.render_widget(
                Paragraph::new(Line::from(Span::styled(
                    " No recorded runs found on daemon. Press [n] to start one.",
                    theme.text_muted_style(),
                ))),
                inner,
            );
            return;
        }

        let items: Vec<ListItem<'_>> = app
            .available_runs
            .iter()
            .map(|run| {
                ListItem::new(Line::from(vec![
                    Span::styled(format!(" {}  ", run.run_id), theme.text_primary_style()),
                    Span::styled(
                        format!(" {} ", run.status.to_ascii_uppercase()),
                        theme.badge_style(&run.status),
                    ),
                    Span::styled(
                        match run.cost.total_cost_usd {
                            Some(spent) => format!("  ${spent:.4}"),
                            None => "  pending".to_string(),
                        },
                        theme.text_secondary_style(),
                    ),
                ]))
            })
            .collect();

        let mut state = ListState::default();
        state.select(Some(app.switcher_selected_index));
        let list = List::new(items)
            .highlight_style(theme.selected_row_style())
            .highlight_symbol("▸");
        frame.render_stateful_widget(list, inner, &mut state);
    }
}

/// Centered human-in-the-loop `PendingInterrupt` approval / clarification modal.
pub struct InterruptModalWidget;

impl InterruptModalWidget {
    pub fn render(frame: &mut Frame<'_>, area: Rect, app: &mut App, theme: &Theme) {
        frame.render_widget(Clear, area);
        let block = Block::default()
            .title(Span::styled(
                " HUMAN INPUT REQUIRED ",
                Style::default()
                    .fg(theme.status_warn)
                    .add_modifier(Modifier::BOLD),
            ))
            .borders(Borders::ALL)
            .border_type(theme.border_type())
            .border_style(Style::default().fg(theme.status_warn).bg(theme.bg_elevated))
            .style(theme.elevated_style());
        let inner = block.inner(area);
        frame.render_widget(block, area);

        let Some(intr) = app
            .projection
            .as_ref()
            .and_then(|p| p.pending_interrupt.clone())
        else {
            return;
        };

        let chunks = Layout::default()
            .direction(Direction::Vertical)
            .constraints([
                Constraint::Length(3),
                Constraint::Length(3),
                Constraint::Min(3),
                Constraint::Length(1),
            ])
            .split(inner);

        frame.render_widget(
            Paragraph::new(Line::from(vec![
                Span::styled(
                    format!(" [{}] ", intr.kind.to_ascii_uppercase()),
                    theme.badge_style("warn"),
                ),
                Span::styled(format!(" {}", intr.prompt), theme.text_primary_style()),
            ]))
            .wrap(Wrap { trim: false }),
            chunks[0],
        );

        let options = if intr.options.is_empty() {
            vec!["approve".to_string(), "reject".to_string()]
        } else {
            intr.options.clone()
        };
        let mut opt_spans = vec![Span::styled(" Decision: ", theme.text_muted_style())];
        for (idx, opt) in options.iter().enumerate() {
            if idx == app.interrupt_form.selected_option_idx {
                opt_spans.push(Span::styled(
                    format!(" [{}] ", opt.to_ascii_uppercase()),
                    Style::default()
                        .fg(theme.bg_canvas)
                        .bg(theme.status_warn)
                        .add_modifier(Modifier::BOLD),
                ));
            } else {
                opt_spans.push(Span::styled(
                    format!("  {}  ", opt),
                    theme.text_secondary_style(),
                ));
            }
        }
        frame.render_widget(Paragraph::new(Line::from(opt_spans)), chunks[1]);

        render_labeled_textarea(
            frame,
            chunks[2],
            "Operator Notes [Tab to focus]",
            &mut app.interrupt_form.notes,
            app.interrupt_form.editing_notes,
            theme,
        );

        frame.render_widget(
            Paragraph::new(Line::from(Span::styled(
                " [y] Approve  [x] Reject  [Enter] Submit  [Tab] Toggle Notes  [Esc] Dismiss",
                theme.text_muted_style(),
            ))),
            chunks[3],
        );
    }
}
