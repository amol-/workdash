use std::collections::BTreeMap;

use zellij_tile::prelude::*;

register_plugin!(WorkdashPlugin);

#[derive(Default)]
struct WorkdashPlugin {
    permission_granted: Option<bool>,
    pending: Vec<(String, String)>,
}

impl ZellijPlugin for WorkdashPlugin {
    fn load(&mut self, _configuration: BTreeMap<String, String>) {
        subscribe(&[EventType::PermissionRequestResult]);
        request_permission(&[
            PermissionType::ReadApplicationState,
            PermissionType::ChangeApplicationState,
            PermissionType::ReadCliPipes,
        ]);
    }

    fn update(&mut self, event: Event) -> bool {
        if let Event::PermissionRequestResult(status) = event {
            self.permission_granted = Some(matches!(status, PermissionStatus::Granted));
            hide_self();
            for (pipe_id, payload) in std::mem::take(&mut self.pending) {
                self.respond(&pipe_id, &payload);
            }
            return true;
        }
        false
    }

    fn pipe(&mut self, message: PipeMessage) -> bool {
        // The entire request is a single CLI argument, not a stream.
        if let (PipeSource::Cli(pipe_id), Some(payload)) = (message.source, message.payload) {
            if self.permission_granted.is_some() {
                self.respond(&pipe_id, &payload);
            } else {
                // Zellij drops host calls while a permission prompt is pending.
                self.pending.push((pipe_id, payload));
            }
        }
        false
    }

    fn render(&mut self, _rows: usize, _cols: usize) {
        print_text("workdash plugin: idle".into());
    }
}

impl WorkdashPlugin {
    fn respond(&self, pipe_id: &str, payload: &str) {
        block_cli_pipe_input(pipe_id);
        let response = if self.permission_granted == Some(true) {
            match payload.strip_suffix('\n') {
                Some(line) => execute(line),
                None => error_response("invalid_request"),
            }
        } else {
            error_response("permission_refused")
        };
        cli_pipe_output(pipe_id, &format!("{response}\n"));
        unblock_cli_pipe_input(pipe_id);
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
