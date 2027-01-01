# workdash

Text-based GitHub work triage dashboard ( <https://alessandro.molina.fyi/workdash/> )

`workdash` pulls together the issues and pull requests that matter to you across
your GitHub repositories, suggests what to pick up next, and makes it easy to
jump into a work item — for a quick review, a deeper AI-assisted analysis, or a
full coding session in a dedicated worktree.

![workdash screenshot](site/img/dashboard.gif)

Linux and macOS (not tested on Windows). Requires Python `>=3.12`, an
authenticated [`gh`](https://cli.github.com/), [Zellij](https://zellij.dev/) `>=0.46.1`,
a viewer command for opening links, and at least one agent CLI tool (for example
`claude`, `codex`, `pi`, or `vibe`).

## Installing workdash

With [`uv`](https://docs.astral.sh/uv/):

```bash
uv tool install workdash
```

### First run

On the first run, `workdash` starts an interactive setup wizard. If `gh` is not
on your `PATH`, it downloads a local copy automatically (run `gh auth login` to
authenticate). Workdash always installs its own pinned Zellij at
`~/.config/workdash/bin/zellij` and prefers it over any `PATH` executable.
A typical first run looks like this
(user input shown after the prompts):

```text
$ workdash
Installing Zellij 0.46.1 from https://.../zellij-x86_64-unknown-linux-musl.tar.gz.
Installed Zellij to: /home/octocat/.config/workdash/bin/zellij

GitHub CLI is not on PATH. Installing a local GitHub CLI binary from https://.../latest.
Installed GitHub CLI to: /home/octocat/.config/workdash/bin/gh

Open command [xdg-open] (Enter to accept):
Does the viewer require its own terminal window? [y/N]
Analysis viewer [workdash view]:
Detected 'claude' on PATH, using analyze: claude -p, launch: claude
Detected 'codex' on PATH, using analyze: codex exec, launch: codex
Agents for analyze (at most 9), commands that run once and print the analysis, e.g. claude -p:
  claude: claude -p
  codex: codex exec
Agents for analyze, add a command (empty to finish):
Agents for code (at most 9), commands that start an interactive coding session, e.g. claude:
  claude: claude
  codex: codex
Agents for code, add a command (empty to finish):
To add or edit agents later, edit 'agents' in /home/octocat/.config/workdash/config.json.
Conversational agents:
  1. claude
  2. codex
Conversational agent [1]:
GitHub username: octocat
Work directory [~/wrk]:
Repositories set to: octocat/*
Todo repository [octocat/todos]:

Configuration saved to /home/octocat/.config/workdash/config.json.
Run 'workdash' again to start the dashboard.
```

The wizard asks for your GitHub username, the viewer command, the analysis
viewer, the agents to use (tools found on your `PATH` are added automatically),
the conversational agent, the working directory for per-item worktrees, the repositories to track
(`<username>/*` by default), and the todo repository. Re-run it at any time
with `workdash --configure`.

To prepare tools without running the wizard or signing in, run `workdash --dependencies`.
It installs the pinned Zellij under `~/.config/workdash/bin` when missing or outdated and a missing
`gh`, never touching a global Zellij; Workdash resolves the managed Zellij before any `PATH` executable.

## Using workdash

```bash
workdash
```

From outside Zellij, this launches the dashboard in `workdash-8765` by default.
To bind another non-wildcard IPv4 address, use `--host HOST[:PORT]` or `WORKDASH_HOST`, not both.
Inside Zellij, the dashboard requires the address inherited from its launcher.

Workdash leaves existing panes in their tabs and reuses a running conversational agent it already tracks.
When adding a tiled pane would rearrange other panes, Workdash opens a floating pane instead.

When manually floating the dashboard or moving it to another tab, leave a non-assistant tiled pane
in the original tab if you keep or later add floating work there. This keeps the tab open when the
assistant exits.

When upgrading an existing Zellij session, close just the old Workdash plugin pane if it is still present;
no session restart is needed. An old untracked assistant keeps its conversation and may stay open
alongside a new tracked assistant.

The conversational agent needs an executable on `PATH` or a path to one, relative to the configured
work directory if not absolute. If it uses a shell alias or function, choose an executable with
`workdash --configure`; coding and analysis are unchanged.

Do not set `WORKDASH_HOST` or `WORKDASH_SESSION_ADDRESS` in the Zellij config or default layout.
If you customize Zellij's socket directory, export the setting in the launching terminal, not in the pane configuration.
Changing these settings through a live Zellij configuration reload is unsupported.

Each row is an issue or pull request; one row is marked `*` as the suggested next pick. Keys:

| Key | Action |
| --- | --- |
| `/` | Filter the list by type, repo, or title (e.g. `IS 42`); press again to clear. |
| `v` | View menu for the selected item: `v` reads it as Markdown in a pane, `o` opens its GitHub URL in your viewer. |
| `r` | Refresh the list from GitHub. |
| `a` | Analyze menu for the selected item: `v` reopens the cached analysis when one exists, `a` then a number runs a fresh analysis with that agent; the result opens in the analysis viewer. |
| `c` | Code menu: launch a coding agent in the item's dedicated worktree, or choose a terminal or an autonomous review. |
| `e` | Edit menu: open a configured editor (or a branch diff) on the item's worktree. |
| `d` | Start an autodispatch session on the selected issue: the agent implements it, reviews the resulting PR, and loops until done. On a todo (TD) row, close the todo instead. While a session is selected in the progress section, `m` toggles its automerge and `r` retries a failed one, resuming its scope with the same settings. |
| `t` | Track menu for the selected item: include work by URL, capture a todo (created as an issue in your todo repository), or pin/unpin the item to keep it at the top of the list. |
| `q` | Quit the dashboard. A Workdash-created tiled pane becomes a shell; a Workdash-created floating pane closes. An existing invoking shell stays open. |

## Workdash CLI

The CLI talks to the running dashboard: `workdash` starts the TUI and a JSON
control API in the same process (default `127.0.0.1:8765`, override with
`WORKDASH_HOST` or `--host HOST[:PORT]`), and the commands below call it.

| Command | Purpose |
| --- | --- |
| `workdash list [--refresh] [--json]` | Print the dashboard items, optionally refreshed from GitHub first. |
| `workdash ready SCOPE [--json]` | List the GitHub work ready to be picked up next. |
| `workdash dispatch SCOPE [--agent NAME] [--group NAME]` | Launch one ready issue with a coding agent. |
| `workdash autodispatch SCOPE [--agent NAME] [--group NAME]` | Start a supervised session that keeps dispatching ready work. |
| `workdash autodispatch-stop SESSION_ID` | Stop a running session. |
| `workdash analyze ITEM [--agent NAME]` | Analyze an item; result is cached and viewable. |
| `workdash review ITEM [--agent NAME]` | Start an autonomous review of an open PR. |
| `workdash chat PROJECT [--agent NAME] [--group NAME] [--json]` | Open or reuse a read-only conversation about a repository. |
| `workdash code ITEM [--agent NAME] [--group NAME] [--autostart] [--autoclose]` | Launch a coding agent in the item's worktree. |
| `workdash edit ITEM [--editor NAME]` | Open a configured editor in the item's worktree. |
| `workdash terminal ITEM [--group NAME]` | Open a shell in the item's worktree. |

`code` and `terminal` open their pane in the Zellij tab named by `--group`, defaulting to the item's project name (created if missing).
| `workdash todo TEXT [--target REPO] [--body BODY]` | Capture a todo; `workdash todo --close ITEM` closes one. |
| `workdash create PARENT --repo REPO --title TITLE --body-file PATH` | Create an issue (`none` parent) or a native sub-issue of `owner/repo#N`; `--body-file -` reads stdin. |
| `workdash info [--all] [--json]` | Report live Workdash-owned Zellij panes and sessions. |
| `workdash birdview [--top N] [--format telegram\|markdown\|json]` | Shareable snapshot of ongoing work. |
| `workdash read PANE_ID [--full]` / `workdash write PANE_ID TEXT` | Read text from / send text to a live pane. |
| `workdash show-config [--json]` | Show the effective configuration. |
| `workdash view DOCUMENT [--target ITEM]` | Read a document — a GitHub item, local file, or URL — in the built-in viewer, and launch work on the item it is about. |

`workdash review` queues a review; its acknowledgement does not mean checkout or review succeeded.
For failures after acknowledgement, check `~/.config/workdash/workdash.log` on the machine running the dashboard.

Global flags: `--configure` (rerun the setup wizard), `--host HOST[:PORT]`
(launch outside Zellij or override the address for a client command), `--debug`, `--version`.

The running server also serves a read-only birdview page at `/birdview` (for example
`http://127.0.0.1:8765/birdview`): ongoing autodispatch sessions and the 10 most recent
items, loaded in the browser from the same birdview JSON API; it never changes state.

### Reading a document

`workdash view DOCUMENT [--target ITEM]` shows a file, URL or GitHub item in
the built-in viewer. `c` and `d` launch work on the item it is about, which
`--target` names for a file or URL; a pull request offers `c` only.

## Agent-controlled dashboard

Workdash is also designed to be driven by another agent, not just by a human
in the TUI. Every CLI command in the table above calls the control API of the
running dashboard, so an agent can list work, launch and supervise coding
sessions, read and write agent panes, and capture todos — while a human keeps
interacting with the same dashboard discursively through that intermediate
agent.

The wizard links the [`workdash-control` skill](src/workdash/skills/workdash-control/SKILL.md)
in the work directory, and the selected conversational agent starts below the dashboard.
It can use `workdash` subcommands to manage work, for example:

```bash
workdash ready any --json                 # what is actionable next
workdash code owner/repo#42 --agent pi    # launch a worker, get its pane_id
workdash read terminal_3 --full           # follow the worker
workdash write terminal_3 "focus on the failing test"
```

## Configuration

Configuration lives in `~/.config/workdash/config.json` (JSON). Edit it directly
or with `workdash --configure`; `workdash show-config` prints the effective
values.

| Option | Purpose | Accepted values |
| --- | --- | --- |
| `github_username` | Your GitHub username; selects what the dashboard tracks. | GitHub login |
| `repositories` | Repositories shown on the dashboard. | List of `owner/repo` or `owner/*` selectors |
| `excluded_repositories` | Repositories hidden from the dashboard. | List of `owner/repo` or `owner/*` selectors |
| `todo_repository` | Where todos are created as issues. | `owner/repo` |
| `workdir` | Directory where per-item git worktrees live. | Absolute path |
| `open` | Viewer command for links and URLs (the URL is appended as the last argument). | Command string, e.g. `"xdg-open"` |
| `open_needs_pane` | Whether the viewer needs its own terminal pane. | `true` / `false` |
| `analysis_viewer` | Viewer for analyses. | `{"command": ..., "format": "markdown"\|"html", "needs_pane": bool}`; default `workdash view` |
| `agents` | Agent tools for analysis and coding. | Map of name → `{"analyze": cmd, "launch": cmd}`; the first entry is the default |
| `conversational_agent` | Agent started alongside the dashboard. | Name of an agent with a launch command |
| `editors` | Editors for the edit menu and `workdash edit`. | Map of name → `{"command": cmd, "needs_pane": bool}`; `{worktree}` in the command is the item's worktree path |
| `listens` | Extra LAN listeners for the control API. | List of `"HOST@IP1,IP2"` entries (trusted clients only) |
| `max_items` | How many dashboard rows are kept; the oldest discovered work beyond this is dropped. | Positive integer; default `100` |

Example with customized values:

```json
{
  "github_username": "octocat",
  "repositories": ["octocat/*", "myorg/backend", "myorg/docs"],
  "excluded_repositories": ["octocat/old-experiments", "myorg/archive/*"],
  "todo_repository": "octocat/todos",
  "workdir": "/home/octocat/worktrees",
  "open": "firefox",
  "open_needs_pane": false,
  "analysis_viewer": {"command": "workdash view", "format": "markdown", "needs_pane": true},
  "agents": {
    "claude": {"analyze": "claude -p", "launch": "claude"},
    "codex": {"analyze": "codex exec", "launch": "codex"}
  },
  "conversational_agent": "claude",
  "editors": {
    "vscode": {"command": "code --new-window {worktree}", "needs_pane": false},
    "vim": {"command": "vim .", "needs_pane": true}
  },
  "listens": ["192.168.1.20@192.168.1.30,192.168.1.0/24"]
}
```

## Joplin sync

Workdash's unauthenticated WebDAV endpoint is plain HTTP: run it only on localhost or a trusted LAN. Use a dedicated Joplin profile with WebDAV target `http://<host>:8765/webdav/`; Disable note history in that profile before syncing; history, encryption, attachments, to-dos, trash, and other Joplin sync features are not supported. Never use an existing profile, as its data and settings may be affected.

## Contributing

`workdash` is developed BDD-first: the scenarios in [`features/`](features/) are
the product specification. See [CONTRIBUTING.md](CONTRIBUTING.md) for the
workflow, and [LICENSE](LICENSE) for the GPLv3 license terms.
