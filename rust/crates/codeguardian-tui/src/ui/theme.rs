//! Single-source-of-truth color and typography token system for `codeguardian-tui`.
//!
//! All widgets, hairline borders, gauges, diff gutters, and `tachyonfx` shader
//! pipelines read exclusively from `Theme`. Updating palette tokens in code or
//! via `[tui.theme]` in `~/.codeguardian/config.toml` re-themes the entire UI
//! and dynamically re-tints every shader transition without touching widget logic.

use std::collections::HashMap;
use std::path::PathBuf;

use ratatui::style::{Color, Modifier, Style};
use ratatui::widgets::BorderType;

/// Complete semantic design token palette for the CodeGuardian TUI.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Theme {
    pub bg_canvas: Color,
    pub bg_elevated: Color,
    pub bg_hover: Color,
    pub border_subtle: Color,
    pub border_focus: Color,
    pub text_primary: Color,
    pub text_secondary: Color,
    pub text_muted: Color,
    pub accent_primary: Color,
    pub accent_secondary: Color,
    pub status_pass: Color,
    pub status_warn: Color,
    pub status_fail: Color,
    pub diff_add_bg: Color,
    pub diff_del_bg: Color,
}

impl Default for Theme {
    fn default() -> Self {
        Self {
            bg_canvas: Color::Rgb(0x00, 0x00, 0x00),
            bg_elevated: Color::Rgb(0x0C, 0x0C, 0x14),
            bg_hover: Color::Rgb(0x16, 0x16, 0x24),
            border_subtle: Color::Rgb(0x26, 0x26, 0x3A),
            border_focus: Color::Rgb(0xC4, 0xB5, 0xFD),
            text_primary: Color::Rgb(0xFF, 0xFF, 0xFF),
            text_secondary: Color::Rgb(0xB4, 0xB4, 0xC8),
            text_muted: Color::Rgb(0x64, 0x64, 0x7A),
            accent_primary: Color::Rgb(0xC4, 0xB5, 0xFD),
            accent_secondary: Color::Rgb(0x93, 0xC5, 0xFD),
            status_pass: Color::Rgb(0xA7, 0xF3, 0xD0),
            status_warn: Color::Rgb(0xFD, 0xE6, 0x8A),
            status_fail: Color::Rgb(0xFC, 0xA5, 0xA5),
            diff_add_bg: Color::Rgb(0x08, 0x22, 0x18),
            diff_del_bg: Color::Rgb(0x26, 0x0B, 0x0F),
        }
    }
}

impl Theme {
    /// Load `Theme::default()` and apply any `[tui.theme]` hex overrides from `config.toml`.
    pub fn load_with_overrides() -> Self {
        let mut theme = Self::default();
        let Some(cfg_path) = resolve_config_toml_path() else {
            return theme;
        };
        let Ok(raw) = std::fs::read_to_string(cfg_path) else {
            return theme;
        };
        let overrides = parse_tui_theme_section(&raw);
        theme.apply_hex_overrides(&overrides);
        theme
    }

    /// Apply `#RRGGBB` hex token overrides by semantic key name.
    pub fn apply_hex_overrides(&mut self, overrides: &HashMap<String, String>) {
        for (key, hex) in overrides {
            let Some(color) = parse_hex_color(hex) else {
                continue;
            };
            match key.as_str() {
                "bg_canvas" => self.bg_canvas = color,
                "bg_elevated" => self.bg_elevated = color,
                "bg_hover" => self.bg_hover = color,
                "border_subtle" => self.border_subtle = color,
                "border_focus" => self.border_focus = color,
                "text_primary" => self.text_primary = color,
                "text_secondary" => self.text_secondary = color,
                "text_muted" => self.text_muted = color,
                "accent_primary" => {
                    self.accent_primary = color;
                    if !overrides.contains_key("border_focus") {
                        self.border_focus = color;
                    }
                }
                "accent_secondary" => self.accent_secondary = color,
                "status_pass" => self.status_pass = color,
                "status_warn" => self.status_warn = color,
                "status_fail" => self.status_fail = color,
                "diff_add_bg" => self.diff_add_bg = color,
                "diff_del_bg" => self.diff_del_bg = color,
                _ => {}
            }
        }
    }

    /// Default border curve style for architectural cards and modals.
    pub fn border_type(&self) -> BorderType {
        BorderType::Rounded
    }

    /// Root canvas surface style.
    pub fn canvas_style(&self) -> Style {
        Style::default().bg(self.bg_canvas).fg(self.text_primary)
    }

    /// Elevated panel surface style.
    pub fn elevated_style(&self) -> Style {
        Style::default().bg(self.bg_elevated).fg(self.text_primary)
    }

    /// Subtle hairline border style for inactive cards.
    pub fn border_subtle_style(&self) -> Style {
        Style::default().fg(self.border_subtle).bg(self.bg_elevated)
    }

    /// Active focus border style for selected cards and modal frames.
    pub fn border_focus_style(&self) -> Style {
        Style::default()
            .fg(self.border_focus)
            .bg(self.bg_elevated)
            .add_modifier(Modifier::BOLD)
    }

    /// Primary crisp white text style.
    pub fn text_primary_style(&self) -> Style {
        Style::default().fg(self.text_primary)
    }

    /// Secondary cool silver text style.
    pub fn text_secondary_style(&self) -> Style {
        Style::default().fg(self.text_secondary)
    }

    /// Muted slate text style for timestamps, tree connectors, and hints.
    pub fn text_muted_style(&self) -> Style {
        Style::default().fg(self.text_muted)
    }

    /// Primary pastel accent style.
    pub fn accent_primary_style(&self) -> Style {
        Style::default()
            .fg(self.accent_primary)
            .add_modifier(Modifier::BOLD)
    }

    /// Secondary pastel accent style.
    pub fn accent_secondary_style(&self) -> Style {
        Style::default().fg(self.accent_secondary)
    }

    /// Selected list row highlight style.
    pub fn selected_row_style(&self) -> Style {
        Style::default()
            .bg(self.bg_hover)
            .fg(self.text_primary)
            .add_modifier(Modifier::BOLD)
    }

    /// Semantic style for a slot or run lifecycle status token.
    pub fn status_style(&self, status: &str) -> Style {
        match status.trim().to_ascii_lowercase().as_str() {
            "completed" | "pass" | "passed" | "proceed" | "ok" | "active" => {
                Style::default().fg(self.status_pass)
            }
            "running" | "in_progress" => Style::default()
                .fg(self.accent_secondary)
                .add_modifier(Modifier::BOLD),
            "interrupted" | "paused" | "warn" | "review" | "awaiting_input" => Style::default()
                .fg(self.status_warn)
                .add_modifier(Modifier::BOLD),
            "failed" | "cancelled" | "canceled" | "block" | "blocked" | "error" => {
                Style::default().fg(self.status_fail)
            }
            _ => Style::default().fg(self.text_muted),
        }
    }

    /// Semantic pill badge style (`fg` on tinted dark surface).
    pub fn badge_style(&self, status: &str) -> Style {
        self.status_style(status)
            .bg(self.bg_hover)
            .add_modifier(Modifier::BOLD)
    }
}

/// Parse a `#RRGGBB` or `RRGGBB` hex string into `Color::Rgb`.
pub fn parse_hex_color(input: &str) -> Option<Color> {
    let clean = input.trim().trim_start_matches('#');
    if clean.len() != 6 {
        return None;
    }
    let r = u8::from_str_radix(&clean[0..2], 16).ok()?;
    let g = u8::from_str_radix(&clean[2..4], 16).ok()?;
    let b = u8::from_str_radix(&clean[4..6], 16).ok()?;
    Some(Color::Rgb(r, g, b))
}

fn resolve_config_toml_path() -> Option<PathBuf> {
    if let Ok(custom_home) = std::env::var("CODEGUARDIAN_HOME") {
        let trimmed = custom_home.trim();
        if !trimmed.is_empty() {
            return Some(PathBuf::from(trimmed).join("config.toml"));
        }
    }
    if let Ok(home) = std::env::var("HOME") {
        return Some(
            PathBuf::from(home)
                .join(".codeguardian")
                .join("config.toml"),
        );
    }
    if let Ok(profile) = std::env::var("USERPROFILE") {
        return Some(
            PathBuf::from(profile)
                .join(".codeguardian")
                .join("config.toml"),
        );
    }
    None
}

fn parse_tui_theme_section(toml_text: &str) -> HashMap<String, String> {
    let mut map = HashMap::new();
    let mut in_theme_section = false;

    for raw_line in toml_text.lines() {
        let line = raw_line.split('#').next().unwrap_or("").trim();
        if line.is_empty() {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') {
            let section = line[1..line.len() - 1].trim();
            in_theme_section = section == "tui.theme";
            continue;
        }
        if !in_theme_section {
            continue;
        }
        if let Some((k, v)) = line.split_once('=') {
            let key = k.trim().to_string();
            let val = v.trim().trim_matches('"').trim_matches('\'').to_string();
            if !key.is_empty() && !val.is_empty() {
                map.insert(key, val);
            }
        }
    }

    map
}
