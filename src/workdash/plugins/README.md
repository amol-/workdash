# Workdash Zellij move plugin

`move_panes.wasm` is the Zellij plugin Workdash uses to move live panes between tabs without restarting them.

## Source

The plugin source is in `move_panes/` and builds a single wasm binary named `workdash_move_panes.wasm`.

## Reproducible build

```bash
cd src/workdash/plugins/move_panes
cargo build --release --target wasm32-wasip1 --locked
cp target/wasm32-wasip1/release/workdash_move_panes.wasm ../move_panes.wasm
sha256sum ../move_panes.wasm
```

Expected SHA-256 for the checked-in artifact:

```text
6a0f90987cc227596904b7421bfaa1a472c2d7cd09055b90b249a338daccbf8b
```
