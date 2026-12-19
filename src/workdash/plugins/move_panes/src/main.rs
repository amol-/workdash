use std::{collections::BTreeMap, fs};

use zellij_tile::prelude::*;

register_plugin!(MovePanesPlugin);

#[derive(Default)]
struct MovePanesPlugin {
    pane_ids: Vec<PaneId>,
    target_tab_id: u32,
    permission_granted: bool,
    permission_refused: bool,
    target_missing: bool,
    target_diverged: bool,
}

impl MovePanesPlugin {
    fn status(&self) -> &'static str {
        if self.target_diverged {
            "target_diverged"
        } else if self.target_missing {
            "target_missing"
        } else if self.permission_refused {
            "permission_refused"
        } else if self.permission_granted {
            "permission_granted"
        } else {
            "waiting_permission"
        }
    }

    fn write_status(&self) {
        let _ = fs::write("/host/status", self.status());
    }
}

impl ZellijPlugin for MovePanesPlugin {
    fn load(&mut self, configuration: BTreeMap<String, String>) {
        self.pane_ids = configuration
            .get("pane_ids")
            .map(String::as_str)
            .unwrap_or_default()
            .split('|')
            .filter_map(|pane_id| {
                let (kind, id) = pane_id.split_once('_')?;
                let id = id.parse::<u32>().ok()?;
                match kind {
                    "terminal" => Some(PaneId::Terminal(id)),
                    "plugin" => Some(PaneId::Plugin(id)),
                    _ => None,
                }
            })
            .collect();
        self.target_tab_id = configuration
            .get("target_tab_id")
            .and_then(|id| id.parse::<u32>().ok())
            .unwrap_or_default();
        self.write_status();
        subscribe(&[EventType::PermissionRequestResult]);
        request_permission(&[
            PermissionType::ReadApplicationState,
            PermissionType::ChangeApplicationState,
        ]);
    }

    fn update(&mut self, event: Event) -> bool {
        match event {
            Event::PermissionRequestResult(PermissionStatus::Granted) => {
                self.permission_granted = true;
                if !self.pane_ids.is_empty() {
                    if let Some(tab) = get_tab_info(self.target_tab_id as usize) {
                        if self.target_tab_id as usize != tab.position {
                            self.target_diverged = true;
                        } else {
                            break_panes_to_tab_with_index(&self.pane_ids, tab.position, false);
                        }
                    } else {
                        self.target_missing = true;
                    }
                }
                self.write_status();
                true
            }
            Event::PermissionRequestResult(_) => {
                self.permission_refused = true;
                self.write_status();
                true
            }
            _ => false,
        }
    }

    fn render(&mut self, _rows: usize, _cols: usize) {
        self.write_status();
        print_text(format!("workdash_move_panes:{}", self.status()).into());
    }
}
