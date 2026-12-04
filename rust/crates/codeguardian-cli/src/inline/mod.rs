//! Inline live-region engine for the terminal stream.
//!
//! Owns the bottom N rows beneath the user's command: each frame is composed
//! off-screen, then written as one buffered update (cursor-up, erase, redraw)
//! so animation never scrolls or flickers. Non-TTY sinks degrade to
//! append-only plain lines. `Drop` restores the cursor on error or interrupt.

pub mod ansi;
pub mod banner;
pub mod diff;
pub mod help;
pub mod progress;
pub mod rows;
pub mod state;

use std::io::{self, IsTerminal, Write};
use std::time::{Duration, Instant};

pub use ansi::palette;
pub use state::{InlineState, RunContext, StepState};

use crate::rpc::RpcStreamEvent;
use ansi::ColorMode;

const FRAME_INTERVAL: Duration = Duration::from_millis(33);
const DEFAULT_WIDTH: usize = 100;
const MIN_WIDTH: usize = 24;

/// Resolved terminal capabilities for one rendering session.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Capabilities {
    pub color: ColorMode,
    pub unicode: bool,
    /// True when in-place cursor updates are safe.
    pub live: bool,
}

impl Capabilities {
    /// Detect capabilities from the environment and stderr TTY status.
    pub fn detect() -> Self {
        let color = ansi::detect_color_mode();
        let tty = io::stderr().is_terminal();
        Self {
            color,
            unicode: ansi::detect_unicode(),
            live: tty && color != ColorMode::Plain,
        }
    }
}

/// Asynchronous control messages for the renderer.
///
/// The backend plug pushes these through a channel so blast analysis and diff
/// excerpts arrive without blocking the render loop.
#[derive(Debug, Clone)]
pub enum UiControl {
    Extras(rows::RowExtras),
    Diff(diff::DiffExcerpt),
    Context(RunContext),
}

/// Live-region renderer bound to stderr, keeping stdout clean for payloads.
pub struct InlineRenderer {
    caps: Capabilities,
    state: InlineState,
    extras: rows::RowExtras,
    diff: Option<diff::DiffExcerpt>,
    control_rx: Option<tokio::sync::mpsc::UnboundedReceiver<UiControl>>,
    width: usize,
    animate: bool,
    started: Instant,
    last_draw: Option<Instant>,
    region_lines: usize,
    cursor_hidden: bool,
    dirty: bool,
    finished: bool,
    last_plain_key: String,
}

#[allow(dead_code)]
impl InlineRenderer {
    /// Construct a renderer, detecting terminal capabilities.
    pub fn new(animate: bool) -> Self {
        Self::with_capabilities(Capabilities::detect(), animate)
    }

    /// Construct a renderer with explicit capabilities (used by tests).
    pub fn with_capabilities(caps: Capabilities, animate: bool) -> Self {
        Self {
            caps,
            state: InlineState::default(),
            extras: rows::RowExtras::default(),
            diff: None,
            control_rx: None,
            width: current_width(),
            animate: animate && caps.live,
            started: Instant::now(),
            last_draw: None,
            region_lines: 0,
            cursor_hidden: false,
            dirty: true,
            finished: false,
            last_plain_key: String::new(),
        }
    }

    pub fn state(&self) -> &InlineState {
        &self.state
    }

    pub fn state_mut(&mut self) -> &mut InlineState {
        &mut self.state
    }

    pub fn capabilities(&self) -> Capabilities {
        self.caps
    }

    /// Attach caller-known facts (target, posture, daemon latency).
    pub fn set_context(&mut self, context: RunContext) {
        self.state.set_context(context);
        self.dirty = true;
    }

    /// Set the caller-supplied extras (blast chain, plan diffstats) directly.
    pub fn set_extras(&mut self, extras: rows::RowExtras) {
        self.extras = extras;
        self.dirty = true;
    }

    /// Set the bounded diff excerpt for card rendering.
    pub fn set_diff(&mut self, excerpt: diff::DiffExcerpt) {
        self.diff = Some(excerpt);
        self.dirty = true;
    }

    /// Attach an async control channel for non-blocking extras/diff updates.
    pub fn set_control_rx(&mut self, rx: tokio::sync::mpsc::UnboundedReceiver<UiControl>) {
        self.control_rx = Some(rx);
    }

    /// Drain pending control messages without blocking.
    fn drain_controls(&mut self) {
        if let Some(rx) = &mut self.control_rx {
            while let Ok(msg) = rx.try_recv() {
                match msg {
                    UiControl::Extras(e) => self.extras = e,
                    UiControl::Diff(d) => self.diff = Some(d),
                    UiControl::Context(c) => self.state.set_context(c),
                }
                self.dirty = true;
            }
        }
    }

    /// Fold a daemon event into the view model and mark the frame dirty.
    pub fn apply(&mut self, event: &RpcStreamEvent) {
        self.state.apply(event);
        self.drain_controls();
        self.dirty = true;
    }

    /// Advance the clock and re-measure the terminal.
    pub fn tick(&mut self) {
        self.state.tick(self.started.elapsed().as_millis() as u64);
        self.drain_controls();
        let width = current_width();
        if width != self.width {
            self.width = width;
            self.dirty = true;
        }
        if self.animate && self.state.is_busy() {
            self.dirty = true;
        }
    }

    /// True when a redraw is due: dirty state and past the frame budget.
    pub fn should_render(&self) -> bool {
        if self.finished || !self.dirty {
            return false;
        }
        match self.last_draw {
            None => true,
            Some(at) => at.elapsed() >= FRAME_INTERVAL,
        }
    }

    /// Render one frame if a redraw is due.
    pub fn render(&mut self) -> io::Result<()> {
        if !self.should_render() {
            return Ok(());
        }
        self.paint(false)
    }

    /// Commit the final frame to scrollback and restore the cursor.
    pub fn finish(&mut self) -> io::Result<()> {
        if self.finished {
            return Ok(());
        }
        self.dirty = true;
        self.paint(true)?;
        self.finished = true;
        Ok(())
    }

    fn paint(&mut self, final_frame: bool) -> io::Result<()> {
        let frame = self.compose_frame(final_frame);
        let mut err = io::stderr();

        if !self.caps.live {
            self.write_plain(&mut err, &frame)?;
            self.last_draw = Some(Instant::now());
            self.dirty = false;
            return Ok(());
        }

        let mut buf = String::with_capacity(1024);
        if !self.cursor_hidden {
            buf.push_str(ansi::hide_cursor());
            self.cursor_hidden = true;
        }
        buf.push_str(&ansi::cursor_up(self.region_lines));
        buf.push_str(ansi::cursor_home_column());

        for line in &frame {
            buf.push_str(ansi::erase_to_eol());
            buf.push_str(line);
            buf.push('\n');
        }

        if frame.len() < self.region_lines {
            let extra = self.region_lines - frame.len();
            for _ in 0..extra {
                buf.push_str(ansi::erase_to_eol());
                buf.push('\n');
            }
            buf.push_str(&ansi::cursor_up(extra));
        }

        if final_frame && self.cursor_hidden {
            buf.push_str(ansi::show_cursor());
            self.cursor_hidden = false;
        }

        err.write_all(buf.as_bytes())?;
        err.flush()?;

        self.region_lines = frame.len();
        self.last_draw = Some(Instant::now());
        self.dirty = false;
        Ok(())
    }

    /// Append-only fallback: emit only when the visible summary changes.
    fn write_plain(&mut self, sink: &mut impl Write, frame: &[String]) -> io::Result<()> {
        let key = frame
            .iter()
            .map(|line| ansi::strip_ansi(line))
            .collect::<Vec<_>>()
            .join("|");
        if key == self.last_plain_key {
            return Ok(());
        }
        self.last_plain_key = key;
        let mut buf = String::new();
        for line in frame {
            buf.push_str(&ansi::strip_ansi(line));
            buf.push('\n');
        }
        sink.write_all(buf.as_bytes())?;
        sink.flush()
    }

    /// Compose the current frame from the row and progress renderers.
    ///
    /// Stream rows are transparent: no obsidian canvas is painted, so the tree
    /// sits inside the user's terminal theme.
    pub fn compose_frame(&self, final_frame: bool) -> Vec<String> {
        let phase = if self.animate && !final_frame {
            (self.started.elapsed().as_millis() / 80) as usize % 10
        } else {
            0
        };
        let style = rows::Style::new(self.caps.color, self.caps.unicode, self.width, phase);
        rows::compose_frame(
            &self.state,
            self.extras.clone(),
            self.diff.as_ref(),
            style,
            final_frame,
        )
    }
}

impl Drop for InlineRenderer {
    fn drop(&mut self) {
        if self.finished {
            return;
        }
        let _ = self.finish();
        if self.cursor_hidden {
            let _ = io::stderr().write_all(ansi::show_cursor().as_bytes());
            let _ = io::stderr().flush();
        }
    }
}

fn current_width() -> usize {
    crossterm::terminal::size()
        .map(|(cols, _)| usize::from(cols).max(MIN_WIDTH))
        .unwrap_or(DEFAULT_WIDTH)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn renderer(live: bool) -> InlineRenderer {
        InlineRenderer::with_capabilities(
            Capabilities {
                color: if live {
                    ColorMode::TrueColor
                } else {
                    ColorMode::Plain
                },
                unicode: true,
                live,
            },
            false,
        )
    }

    fn sample(state: &mut InlineState) {
        state.apply_projection(&json!({
            "run_id": "run-1", "seq": 3, "status": "running",
            "progress": { "completed_units": 1, "total_units": 4, "estimating": false },
            "cost": { "status": "pending", "total_cost_usd": null },
            "slots": [
                { "name": "recon", "status": "completed", "duration_ms": 12 },
                { "name": "blast", "status": "running" }
            ]
        }));
    }

    #[test]
    fn frame_lines_fit_terminal_width() {
        let mut r = renderer(true);
        sample(r.state_mut());
        for line in r.compose_frame(false) {
            assert!(ansi::display_width(&line) <= r.width);
        }
        r.finished = true;
    }

    #[test]
    fn plain_frame_contains_no_escape_sequences() {
        let mut r = renderer(false);
        sample(r.state_mut());
        for line in r.compose_frame(false) {
            assert!(!line.contains('\x1b'));
        }
        r.finished = true;
    }

    #[test]
    fn non_live_sink_appends_without_cursor_codes() {
        let mut r = renderer(false);
        sample(r.state_mut());
        let frame = r.compose_frame(false);
        let mut sink: Vec<u8> = Vec::new();
        r.write_plain(&mut sink, &frame).expect("plain write");
        let text = String::from_utf8(sink).expect("utf8");
        assert!(!text.contains('\x1b'));
        assert!(text.contains("recon"));
        r.finished = true;
    }

    #[test]
    fn repeated_plain_frames_are_deduplicated() {
        let mut r = renderer(false);
        sample(r.state_mut());
        let frame = r.compose_frame(false);
        let mut sink: Vec<u8> = Vec::new();
        r.write_plain(&mut sink, &frame).expect("first");
        r.write_plain(&mut sink, &frame).expect("second");
        let text = String::from_utf8(sink).expect("utf8");
        assert_eq!(text.matches("recon").count(), 1);
        r.finished = true;
    }

    #[test]
    fn render_is_rate_limited_and_dirty_gated() {
        let mut r = renderer(false);
        assert!(r.should_render());
        r.dirty = false;
        assert!(!r.should_render());
        r.dirty = true;
        r.last_draw = Some(Instant::now());
        assert!(!r.should_render());
        r.finished = true;
    }

    #[test]
    fn set_extras_marks_frame_dirty() {
        let mut r = renderer(true);
        r.dirty = false;
        r.set_extras(rows::RowExtras {
            blast_crates: Some(3),
            ..Default::default()
        });
        assert!(r.dirty);
        r.finished = true;
    }

    #[test]
    fn set_diff_marks_frame_dirty() {
        let mut r = renderer(true);
        r.dirty = false;
        r.set_diff(diff::DiffExcerpt::default());
        assert!(r.dirty);
        r.finished = true;
    }
}
