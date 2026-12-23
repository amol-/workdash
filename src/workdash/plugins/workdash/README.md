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
zellij --session SESSION pipe --plugin file:/abs/path/workdash.wasm \
    --name workdash -- $'{"command":"move_panes","pane_ids":["terminal_6"],"target_tab_id":2}\n' \
    < /dev/null
```

Send one newline-terminated JSON object in one CLI argument; streaming input
is not supported. The plugin writes one newline-terminated JSON object to
stdout, then the CLI exits. Responses are `{"ok":true}` or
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

New sessions load the plugin through Zellij's `load_plugins` configuration.
When the launcher restarts a dashboard in a live or restored session, it loads
any missing instance once a client attaches. The move command requires the
plugin to already be loaded. The plugin requests `ReadCliPipes`,
`ReadApplicationState`, and `ChangeApplicationState`. Workdash focuses Zellij's
native prompt if a move is requested before it is answered. The plugin hides
after the permission result; approved instances are reused, and grants are
cached by plugin URL.

Without `ReadCliPipes`, Zellij can return no output after denial. Workdash
reports an error and unloads the plugin, as it does when a move times out with
a permission prompt open. Quit the dashboard but keep its terminal attached to
Zellij. Restart Workdash at the same address from another terminal outside Zellij,
then retry the move and approve the prompt. The plugin only
listens for the permission handshake; there is no persistent channel or push.
