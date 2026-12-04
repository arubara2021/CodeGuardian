//! Input event translator mapping Crossterm key and mouse events into `UiAction`.
//!
//! Separates hardware terminal input decoding from state mutation so keybindings,
//! modal text input routing, and future custom shortcut profiles remain isolated
//! and testable.

use crossterm::event::{
    Event, KeyCode, KeyEvent, KeyEventKind, KeyModifiers, MouseButton, MouseEvent, MouseEventKind,
};

use crate::app::{ActiveModal, App, InspectorTab, NewRunField};

/// High-level semantic intent produced by keyboard or mouse interaction.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UiAction {
    None,
    Quit,
    SelectPrevSlot,
    SelectNextSlot,
    SwitchTab(InspectorTab),
    NextTab,
    PrevTab,
    ScrollUp(u16),
    ScrollDown(u16),
    OpenNewRunModal,
    OpenRunSwitcher,
    OpenInterruptModal,
    CloseModal,
    TogglePause,
    CancelSlot,
    CancelGroup,
    RetrySlotClean,
    RetrySlotWithPrior,
    VerifyAudit,
    ModalNextField,
    ModalPrevField,
    ModalToggleMode,
    ModalSubmit,
    ModalSelectPrevOption,
    ModalSelectNextOption,
    ModalQuickDecision(String),
    ModalTextInput(KeyEvent),
}

/// Decode a raw `crossterm::event::Event` into a context-aware `UiAction`.
pub fn map_terminal_event(app: &App, event: Event) -> UiAction {
    match event {
        Event::Key(key) => {
            if key.kind == KeyEventKind::Release {
                return UiAction::None;
            }
            map_key_event(app, key)
        }
        Event::Mouse(mouse) => map_mouse_event(app, mouse),
        Event::Resize(_, _) | Event::FocusGained | Event::FocusLost | Event::Paste(_) => {
            UiAction::None
        }
    }
}

/// Apply a `UiAction` to `App`.
pub fn dispatch_ui_action(app: &mut App, action: UiAction) {
    match action {
        UiAction::None => {}
        UiAction::Quit => {
            app.should_quit = true;
        }
        UiAction::SelectPrevSlot => app.select_prev_slot(),
        UiAction::SelectNextSlot => app.select_next_slot(),
        UiAction::SwitchTab(tab) => app.set_tab(tab),
        UiAction::NextTab => app.set_tab(app.active_tab.next()),
        UiAction::PrevTab => app.set_tab(app.active_tab.prev()),
        UiAction::ScrollUp(lines) => scroll_active_pane(app, -(lines as i32)),
        UiAction::ScrollDown(lines) => scroll_active_pane(app, lines as i32),
        UiAction::OpenNewRunModal => app.open_new_run_modal(),
        UiAction::OpenRunSwitcher => app.open_run_switcher(),
        UiAction::OpenInterruptModal => app.open_interrupt_modal(),
        UiAction::CloseModal => app.close_modal(),
        UiAction::TogglePause => app.toggle_pause_active_run(),
        UiAction::CancelSlot => app.cancel_selected_slot(),
        UiAction::CancelGroup => app.cancel_selected_group(),
        UiAction::RetrySlotClean => app.retry_selected_slot(false),
        UiAction::RetrySlotWithPrior => app.retry_selected_slot(true),
        UiAction::VerifyAudit => app.trigger_audit_verify(),
        UiAction::ModalNextField => {
            if app.active_modal == ActiveModal::NewRun {
                app.new_run_form.focused = app.new_run_form.focused.next();
            } else if app.active_modal == ActiveModal::Interrupt {
                app.interrupt_form.editing_notes = !app.interrupt_form.editing_notes;
            }
        }
        UiAction::ModalPrevField => {
            if app.active_modal == ActiveModal::NewRun {
                app.new_run_form.focused = app.new_run_form.focused.prev();
            } else if app.active_modal == ActiveModal::Interrupt {
                app.interrupt_form.editing_notes = !app.interrupt_form.editing_notes;
            }
        }
        UiAction::ModalToggleMode => {
            if app.active_modal == ActiveModal::NewRun {
                app.new_run_form.toggle_mode();
            }
        }
        UiAction::ModalSubmit => match app.active_modal {
            ActiveModal::NewRun => app.submit_new_run(),
            ActiveModal::RunSwitcher => app.confirm_run_switcher_selection(),
            ActiveModal::Interrupt => app.submit_interrupt_resolution(None),
            ActiveModal::None => {}
        },
        UiAction::ModalSelectPrevOption => match app.active_modal {
            ActiveModal::RunSwitcher => {
                let len = app.available_runs.len();
                if len > 0 {
                    app.switcher_selected_index = if app.switcher_selected_index == 0 {
                        len - 1
                    } else {
                        app.switcher_selected_index - 1
                    };
                }
            }
            ActiveModal::Interrupt => {
                let len = interrupt_option_count(app);
                if len > 0 {
                    app.interrupt_form.selected_option_idx =
                        if app.interrupt_form.selected_option_idx == 0 {
                            len - 1
                        } else {
                            app.interrupt_form.selected_option_idx - 1
                        };
                }
            }
            _ => {}
        },
        UiAction::ModalSelectNextOption => match app.active_modal {
            ActiveModal::RunSwitcher => {
                let len = app.available_runs.len();
                if len > 0 {
                    app.switcher_selected_index = (app.switcher_selected_index + 1) % len;
                }
            }
            ActiveModal::Interrupt => {
                let len = interrupt_option_count(app);
                if len > 0 {
                    app.interrupt_form.selected_option_idx =
                        (app.interrupt_form.selected_option_idx + 1) % len;
                }
            }
            _ => {}
        },
        UiAction::ModalQuickDecision(decision) => {
            if app.active_modal == ActiveModal::Interrupt {
                app.submit_interrupt_resolution(Some(decision.as_str()));
            }
        }
        UiAction::ModalTextInput(key) => match app.active_modal {
            ActiveModal::NewRun => {
                if let Some(area) = app.new_run_form.active_textarea_mut() {
                    area.input(key);
                }
            }
            ActiveModal::Interrupt => {
                app.interrupt_form.notes.input(key);
            }
            _ => {}
        },
    }
}

fn map_key_event(app: &App, key: KeyEvent) -> UiAction {
    if key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('c') {
        return UiAction::Quit;
    }

    match app.active_modal {
        ActiveModal::NewRun => map_new_run_modal_key(app, key),
        ActiveModal::RunSwitcher => map_switcher_modal_key(key),
        ActiveModal::Interrupt => map_interrupt_modal_key(app, key),
        ActiveModal::None => map_workspace_key(key),
    }
}

fn map_workspace_key(key: KeyEvent) -> UiAction {
    match key.code {
        KeyCode::Char('q') => UiAction::Quit,
        KeyCode::Up | KeyCode::Char('k') => UiAction::SelectPrevSlot,
        KeyCode::Down | KeyCode::Char('j') => UiAction::SelectNextSlot,
        KeyCode::Char('1') => UiAction::SwitchTab(InspectorTab::Stream),
        KeyCode::Char('2') => UiAction::SwitchTab(InspectorTab::Diff),
        KeyCode::Char('3') => UiAction::SwitchTab(InspectorTab::BlastRadius),
        KeyCode::Tab => UiAction::NextTab,
        KeyCode::BackTab => UiAction::PrevTab,
        KeyCode::PageUp => UiAction::ScrollUp(8),
        KeyCode::PageDown => UiAction::ScrollDown(8),
        KeyCode::Char('n') => UiAction::OpenNewRunModal,
        KeyCode::Char('l') => UiAction::OpenRunSwitcher,
        KeyCode::Char('i') => UiAction::OpenInterruptModal,
        KeyCode::Char('p') => UiAction::TogglePause,
        KeyCode::Char('c') => UiAction::CancelSlot,
        KeyCode::Char('C') => UiAction::CancelGroup,
        KeyCode::Char('r') => UiAction::RetrySlotClean,
        KeyCode::Char('R') => UiAction::RetrySlotWithPrior,
        KeyCode::Char('a') => UiAction::VerifyAudit,
        _ => UiAction::None,
    }
}

fn map_new_run_modal_key(app: &App, key: KeyEvent) -> UiAction {
    match key.code {
        KeyCode::Esc => UiAction::CloseModal,
        KeyCode::Tab => UiAction::ModalNextField,
        KeyCode::BackTab => UiAction::ModalPrevField,
        KeyCode::Enter => {
            if key.modifiers.contains(KeyModifiers::CONTROL)
                || app.new_run_form.focused != NewRunField::Directive
            {
                UiAction::ModalSubmit
            } else {
                UiAction::ModalTextInput(key)
            }
        }
        KeyCode::Char(' ') | KeyCode::Left | KeyCode::Right
            if app.new_run_form.focused == NewRunField::Mode =>
        {
            UiAction::ModalToggleMode
        }
        _ => {
            if app.new_run_form.focused == NewRunField::Mode {
                UiAction::None
            } else {
                UiAction::ModalTextInput(key)
            }
        }
    }
}

fn map_switcher_modal_key(key: KeyEvent) -> UiAction {
    match key.code {
        KeyCode::Esc | KeyCode::Char('q') => UiAction::CloseModal,
        KeyCode::Up | KeyCode::Char('k') => UiAction::ModalSelectPrevOption,
        KeyCode::Down | KeyCode::Char('j') => UiAction::ModalSelectNextOption,
        KeyCode::Enter => UiAction::ModalSubmit,
        _ => UiAction::None,
    }
}

fn map_interrupt_modal_key(app: &App, key: KeyEvent) -> UiAction {
    match key.code {
        KeyCode::Esc => UiAction::CloseModal,
        KeyCode::Tab | KeyCode::BackTab => UiAction::ModalNextField,
        KeyCode::Enter => {
            if !app.interrupt_form.editing_notes || key.modifiers.contains(KeyModifiers::CONTROL) {
                UiAction::ModalSubmit
            } else {
                UiAction::ModalTextInput(key)
            }
        }
        KeyCode::Up | KeyCode::Char('k') if !app.interrupt_form.editing_notes => {
            UiAction::ModalSelectPrevOption
        }
        KeyCode::Down | KeyCode::Char('j') if !app.interrupt_form.editing_notes => {
            UiAction::ModalSelectNextOption
        }
        KeyCode::Char('y') | KeyCode::Char('Y') if !app.interrupt_form.editing_notes => {
            UiAction::ModalQuickDecision("approve".to_string())
        }
        KeyCode::Char('x') | KeyCode::Char('X') if !app.interrupt_form.editing_notes => {
            UiAction::ModalQuickDecision("reject".to_string())
        }
        _ if app.interrupt_form.editing_notes => UiAction::ModalTextInput(key),
        _ => UiAction::None,
    }
}

fn map_mouse_event(app: &App, mouse: MouseEvent) -> UiAction {
    match mouse.kind {
        MouseEventKind::ScrollUp => match app.active_modal {
            ActiveModal::RunSwitcher | ActiveModal::Interrupt => UiAction::ModalSelectPrevOption,
            ActiveModal::None => UiAction::ScrollUp(3),
            ActiveModal::NewRun => UiAction::None,
        },
        MouseEventKind::ScrollDown => match app.active_modal {
            ActiveModal::RunSwitcher | ActiveModal::Interrupt => UiAction::ModalSelectNextOption,
            ActiveModal::None => UiAction::ScrollDown(3),
            ActiveModal::NewRun => UiAction::None,
        },
        MouseEventKind::Down(MouseButton::Left) => {
            if app.active_modal == ActiveModal::None && mouse.row <= 2 {
                if mouse.column >= 45 && mouse.column < 56 {
                    return UiAction::SwitchTab(InspectorTab::Stream);
                }
                if mouse.column >= 56 && mouse.column < 65 {
                    return UiAction::SwitchTab(InspectorTab::Diff);
                }
                if mouse.column >= 65 && mouse.column < 82 {
                    return UiAction::SwitchTab(InspectorTab::BlastRadius);
                }
            }
            UiAction::None
        }
        _ => UiAction::None,
    }
}

fn scroll_active_pane(app: &mut App, delta: i32) {
    let target = match app.active_tab {
        InspectorTab::Stream => &mut app.stream_scroll,
        InspectorTab::Diff => &mut app.diff_scroll,
        InspectorTab::BlastRadius => &mut app.blast_scroll,
    };
    if delta < 0 {
        for _ in 0..delta.unsigned_abs() {
            target.scroll_up();
        }
    } else {
        for _ in 0..(delta as u32) {
            target.scroll_down();
        }
    }
}

fn interrupt_option_count(app: &App) -> usize {
    app.projection
        .as_ref()
        .and_then(|p| p.pending_interrupt.as_ref())
        .map(|i| {
            if i.options.is_empty() {
                2
            } else {
                i.options.len()
            }
        })
        .unwrap_or(2)
}
