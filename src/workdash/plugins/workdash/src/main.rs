use std::collections::BTreeMap;

use zellij_tile::prelude::*;

register_shared_plugin!(WorkdashPlugin);

#[derive(Default)]
struct WorkdashPlugin {
    permission_slot: Option<SlotId>,
    permission_granted: bool,
}

impl ZellijSharedPlugin for WorkdashPlugin {
    fn load(&mut self, _configuration: BTreeMap<String, String>) {
        subscribe(&[EventType::PermissionRequestResult]);
    }

    fn slot_added(&mut self, slot: Slot) {
        if self.permission_slot.is_none() {
            self.permission_slot = Some(slot.id);
            subscribe(&[EventType::Timer]);
            // Let Zellij enqueue the new pane before we ask it to show the prompt.
            set_timeout(0.0);
        }
    }

    fn update(&mut self, event: Event, _context: EventContext) -> RenderResponse {
        if let Event::Timer(_) = event {
            unsubscribe(&[EventType::Timer]);
            request_permission(&[
                PermissionType::ReadApplicationState,
                PermissionType::ChangeApplicationState,
                PermissionType::ReadCliPipes,
            ]);
        }
        if let (Event::PermissionRequestResult(status), Some(slot_id)) =
            (event, self.permission_slot)
        {
            self.permission_granted = matches!(status, PermissionStatus::Granted);
            if self.permission_granted {
                let _ = hide_slot(slot_id);
            } else {
                let _ = close_slot(slot_id);
            }
            return RenderResponse::All;
        }
        RenderResponse::Nothing
    }

    fn pipe(&mut self, message: PipeMessage, _context: EventContext) -> RenderResponse {
        let Some(slot_id) = self.permission_slot else {
            return RenderResponse::Nothing;
        };
        if self.permission_granted && message.name == format!("workdash:plugin_{slot_id}") {
            // The entire request is a single CLI argument, not a stream.
            if let (PipeSource::Cli(pipe_id), Some(payload)) = (message.source, message.payload) {
                block_cli_pipe_input(&pipe_id);
                let response = match payload.strip_suffix('\n') {
                    Some(line) => execute(line),
                    None => error_response("invalid_request"),
                };
                cli_pipe_output(&pipe_id, &format!("{response}\n"));
                unblock_cli_pipe_input(&pipe_id);
            }
        }
        RenderResponse::Nothing
    }

    fn render(&mut self, _rows: usize, _cols: usize, _slot_id: SlotId, _client_id: ClientId) {
        print_text("workdash plugin: idle".into());
    }
}

fn execute(request_line: &str) -> serde_json::Value {
    let request: serde_json::Value = match serde_json::from_str(request_line) {
        Ok(request) => request,
        Err(_) => return error_response("invalid_request"),
    };
    match request.get("command").and_then(|command| command.as_str()) {
        Some("move_panes") => move_panes(&request),
        _ => error_response("unknown_command"),
    }
}

fn move_panes(request: &serde_json::Value) -> serde_json::Value {
    let Some(pane_ids) = request.get("pane_ids").and_then(|ids| ids.as_array()) else {
        return error_response("invalid_request");
    };
    let mut panes = Vec::with_capacity(pane_ids.len());
    for pane_id in pane_ids {
        match pane_id.as_str().and_then(parse_pane_id) {
            Some(pane_id) => panes.push(pane_id),
            None => return error_response("invalid_request"),
        }
    }
    let Some(target_tab_id) = request
        .get("target_tab_id")
        .and_then(|tab_id| usize::try_from(tab_id.as_u64()?).ok())
    else {
        return error_response("invalid_request");
    };
    match get_tab_info(target_tab_id) {
        None => error_response("target_missing"),
        // Zellij 0.46.1 moves panes by tab position, so a target whose stable ID
        // no longer matches its position cannot be addressed safely.
        Some(tab) if tab.position != target_tab_id => error_response("target_diverged"),
        Some(tab) => {
            break_panes_to_tab_with_index(&panes, tab.position, false);
            serde_json::json!({"ok": true})
        }
    }
}

fn parse_pane_id(text: &str) -> Option<PaneId> {
    let (kind, id) = text.split_once('_')?;
    let id = id.parse::<u32>().ok()?;
    match kind {
        "terminal" => Some(PaneId::Terminal(id)),
        "plugin" => Some(PaneId::Plugin(id)),
        _ => None,
    }
}

fn error_response(error: &str) -> serde_json::Value {
    serde_json::json!({"ok": false, "error": error})
}
