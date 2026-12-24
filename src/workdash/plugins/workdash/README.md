# Workdash Zellij plugin

`workdash.wasm` runs one-shot Workdash commands against Zellij. The old
`move_panes.wasm` launcher and status-file protocol are retired.

## Build

The supported pair is Zellij **0.46.1** (server and CLI) and `zellij-tile`
**0.46.1**. The crate pins Rust 1.100.1 and the `wasm32-wasip1` target in
`rust-toolchain.toml` and dependencies in `Cargo.lock`.

From the repository root:

```bash
cd src/workdash/plugins/workdash
cargo build --release --target wasm32-wasip1 --locked
cp target/wasm32-wasip1/release/workdash.wasm ../workdash.wasm
sha256sum ../workdash.wasm
```

Compare the result with the SHA-256 in [../README.md](../README.md).

## Protocol

```bash
zellij --session SESSION pipe --name workdash:plugin_8 -- \
    $'{"command":"move_panes","pane_ids":["terminal_6"],"target_tab_id":2}\n' < /dev/null
```

After approving the plugin, send one newline-terminated JSON object in one CLI
argument; streaming input is not supported. Use `workdash:plugin_N`, where
`plugin_N` is the permission pane's ID (in this example, `plugin_8`). A named
broadcast without `--plugin` cannot start a replacement plugin. Only the
instance with that exact name replies, once even with multiple terminals
attached. It writes one newline-terminated JSON object to stdout, then the CLI
exits.
Responses are `{"ok":true}` or
`{"ok":false,"error":"<code>"}`. The label supplied with `--name` is not the
pipe ID: the plugin blocks, writes to, and unblocks the exact `PipeSource::Cli`
ID from Zellij.

| Command | Fields | Effect |
| --- | --- | --- |
| `move_panes` | `pane_ids` (typed `terminal_N` or `plugin_N` IDs), `target_tab_id` (stable Zellij tab ID) | Move existing panes without restarting them. |

Errors include `invalid_request`, `unknown_command`, `target_missing`, and
`target_diverged`. Zellij 0.46.1's move-by-ID shim passes the stable ID where a
position is expected. To preserve safe behavior after tab closures, Workdash
refuses a move if the target ID and position differ. The caller re-lists panes
to verify the move rather than trusting the instruction acknowledgment.

## Loading and permissions

New sessions load Workdash in a floating plugin pane in the dashboard tab,
without replacing the user's configured background plugins. A reopened dashboard
can serve API requests while detached. To restore a missing plugin pane, attach
and select the dashboard tab, then press Space there. With multiple attached
clients, selecting the tab alone may leave Zellij's CLI targeting the last
client that typed. Workdash leaves the clients' focus alone.

The plugin requests `ReadCliPipes`, `ReadApplicationState`, and
`ChangeApplicationState`. Answer the native prompt in the dashboard tab;
if needed, show Zellij's floating panes and select the prompt. While permission
is pending, Zellij completes the move command without a reply or moving panes.
Workdash retries these empty replies for a limited time. Approved instances are
reused whether visible or hidden; grants are cached by plugin URL.

If the wait expires, approve the existing prompt and retry the move. If you
declined the prompt, quit the dashboard but keep its terminal attached to Zellij.
Restart Workdash at the same address from another terminal outside Zellij, then
select the dashboard tab, press Space there, and approve the new prompt before
retrying the move.
There is no persistent channel or push.
