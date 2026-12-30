# Notes for agents working on this repository

Before starting any work, read these files in order:

1. **README.md** – Project overview, installation, and usage.
2. **CONTRIBUTING.md** – Core rules, especially BDD-first workflow and the distinction between user-facing BDD scenarios and implementation-detail tests.
3. **DESIGN.md** – Mandatory design rules. All changes must follow them.

## README assumptions

- `README.md` is a quick reference and first-run user guide, not a reference manual: document only what a user needs to install, configure, and operate Workdash.
- Keep every addition to a single paragraph of two or three lines.

## Repository and worktree assumptions

- Use the repository's current name. Users only interact with the new name after a rename; do not add rename-specific handling.
- Assume Workdash operates only in worktrees it creates and names. Do not add support for hand-made or manually renamed worktrees.

## Issue and pull request assumptions

- Use `GitHubClient.fetch_linked_issues_for_pull_request` to resolve a PR's linked issue. Fetch PR work state only when deciding what work to do, not to discover the link.
- Coding an authored PR that closes an issue is the same as coding the issue. A PR with no linked issue uses its own worktree. If an issue is later linked, plan-first coding uses the issue worktree and leaves the old PR worktree alone.
- For plan-first coding, include launch context for only the most recently created open PR you authored that closes the issue, whether or not the issue worktree already exists. The issue chooses the checkout.

## Zellij session assumptions

- Workdash runs inside a Zellij session. Its actions operate only in that same session; cross-session capabilities are out of scope.
- Workdash sets `WORKDASH_HOST` for the Zellij sessions it creates and every pane inherits it, so commands inside the session already point at its dashboard; add no per-command address handling.
- When Workdash quits, it no longer manages any remaining panes. On a later run, Workdash can discover panes it created in the current session and should generally reuse them rather than create duplicates.

## Verifying visual/TUI behavior

To reproduce or verify a rendering bug, drive a real running app inside a real
zellij session instead of guessing. Zellij can be scripted end to end:

- `zellij -s NAME action new-pane --cwd DIR -- CMD` – start the app in a pane.
- `zellij -s NAME action toggle-fullscreen` / `resize` – change the pane size.
- `zellij -s NAME action write-chars k` – send keystrokes to the app.
- `zellij -s NAME action dump-screen FILE` – dump what is actually on screen.

`dump-screen` gives the terminal contents as text, so a rendering bug becomes an
assertion (compare the dumped rows against what should be there) instead of a
screenshot. Run the session itself under a PTY (`pty.fork()` + `TIOCSWINSZ`) to
control its size headlessly.

When using this, check the harness varies what it claims to vary (e.g. that the
child process really receives the environment variable being tested), and run
each variant more than once before concluding.

## Process cleanup

- After every test run or video or website generator run, confirm it left no owned processes running, including Zellij processes. Avoid killing the terminal running the command: doing so prevents proper teardown.

## TurboGears HTTP API

- Rely on the "gearbox tg2docs" command to have access to turbogears documentation and prefer documented best-practices

## Quick reminders

- Feature files describe only the user experience and externally observable behavior, never how the software works internally.
- Implementation details, corner cases, and internal mechanisms go in normal unit/integration tests.
- Keep changes minimal and focused.
- For rare or obscure cases outside the expected flow, fail gracefully with a clear error instead of adding complex recovery heuristics.
- If GitHub can't provide issue or PR data, treat it as unavailable rather than adding complex heuristics to reconstruct it.
- Match existing style; see `pyproject.toml` for lint/format config and run `ruff check` and `ruff format`.

## Never touch the running server or its Zellij session

Workdash agents may be running right now against the default server port (8765) and its Zellij session; killing either destroys in-flight work.

- Never stop, restart, or reconfigure a Workdash server or its Zellij session on the default port (8765) from an agent session, a test, or a shell command. That includes `workdash` server shutdown commands, `zellij kill-session`, `pkill`/`killall` on `workdash` or `zellij`, and anything else that would terminate the dashboard or its panes.
- Never kill or restart the main Zellij session, even "just to clean up". It owns every running agent pane.
- If a test or experiment needs a server, use a different port and a separate session (e.g. `WORKDASH_HOST`/port override, a dedicated Zellij session name), and tear only that one down.
- Process cleanup in tests must target only processes the test itself started; never sweep processes by name. See "Process cleanup" above: avoid killing the terminal running the command.
- If something looks stuck, report it and stop. Do not "fix" it by restarting the shared infrastructure.
