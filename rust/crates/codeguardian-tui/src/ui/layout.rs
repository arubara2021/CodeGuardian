//! Cassowary constraint layout solver for the `codeguardian-tui` workspace.
//!
//! Partitions the viewport into a 3-row telemetry header, a 32% left rail
//! (housing the grouped swarm roster and bottom budget/integrity card), a 68%
//! right inspector pane, a 1-row keybind footer, and centered 64% x 45% modal
//! overlays with responsive narrow-terminal fallbacks.

use ratatui::layout::{Constraint, Direction, Flex, Layout, Rect};

/// Resolved screen rectangles for one frame of the primary workspace.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WorkspaceLayout {
    pub root: Rect,
    pub header: Rect,
    pub body: Rect,
    pub left_rail: Rect,
    pub swarm_roster: Rect,
    pub budget_audit: Rect,
    pub right_inspector: Rect,
    pub footer: Rect,
}

/// Compute the deterministic workspace layout rectangles for `area`.
pub fn compute_workspace_layout(area: Rect) -> WorkspaceLayout {
    let vertical = Layout::default()
        .direction(Direction::Vertical)
        .constraints([
            Constraint::Length(3),
            Constraint::Min(8),
            Constraint::Length(1),
        ])
        .split(area);

    let header = vertical[0];
    let body = vertical[1];
    let footer = vertical[2];

    let (left_rail, right_inspector) = if body.width < 92 {
        let stacked = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Percentage(42), Constraint::Percentage(58)])
            .split(body);
        (stacked[0], stacked[1])
    } else {
        let columns = Layout::default()
            .direction(Direction::Horizontal)
            .constraints([Constraint::Percentage(32), Constraint::Percentage(68)])
            .split(body);
        (columns[0], columns[1])
    };

    let left_sections = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Min(7), Constraint::Length(7)])
        .split(left_rail);

    WorkspaceLayout {
        root: area,
        header,
        body,
        left_rail,
        swarm_roster: left_sections[0],
        budget_audit: left_sections[1],
        right_inspector,
        footer,
    }
}

/// Compute a centered modal overlay rectangle sized at `64% x 45%` with minimum bounds.
pub fn centered_modal_rect(area: Rect) -> Rect {
    centered_rect_percent(area, 64, 45, 52, 14)
}

/// Compute a centered rectangle by percentage with minimum cell dimensions.
pub fn centered_rect_percent(
    area: Rect,
    percent_x: u16,
    percent_y: u16,
    min_width: u16,
    min_height: u16,
) -> Rect {
    let target_w = ((u32::from(area.width) * u32::from(percent_x)) / 100) as u16;
    let width = target_w.max(min_width).min(area.width);

    let target_h = ((u32::from(area.height) * u32::from(percent_y)) / 100) as u16;
    let height = target_h.max(min_height).min(area.height);

    let [vertical_band] = Layout::vertical([Constraint::Length(height)])
        .flex(Flex::Center)
        .areas(area);
    let [centered] = Layout::horizontal([Constraint::Length(width)])
        .flex(Flex::Center)
        .areas(vertical_band);
    centered
}
