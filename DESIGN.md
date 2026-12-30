# Design direction

A change in an agent pane's content means the agent is doing work. Treat any
content change as activity and recovery from an idle or blocked state, regardless
of whether it followed human input or the agent resumed on its own. Do not try
to distinguish the cause of the change.

## Converge, don't detect

When the desired end state is known, a simple action repeated over time will
reach it, even if individual passes are imperfect: each pass notices what is
missing and corrects it on the next one. There is no need to detect whether
the work was really done or to make each pass perfect. Autodispatch works
this way — it re-dispatches until the pull request is open, mergeable, CI
green and free of unresolved review threads. If the only cost of a wasted
pass is time or tokens, that cost is acceptable: prefer simple code that
converges over complex heuristics that aim for a perfect result.

When GitHub already provides an answer through `gh`, use it instead of reconstructing it locally. For example, use GitHub’s reported PR mergeability rather than simulating a merge to detect conflicts. Use local Git for facts GitHub cannot see, such as unpublished work.

Workdash does not open multiple pull requests to solve one issue. When starting
from an issue, assume there is one PR solving it. If GitHub returns a list of
matching PRs, use the first rather than adding disambiguation logic. This
assumption does not override an explicitly selected PR.

For work started by Workdash from an issue, assume there is at most one
worktree for that work, created and named by Workdash for the issue. Do not
add logic to discover or reconcile duplicate worktrees for that work.

Exceptional conditions do not normally need automatic recovery. Prefer a clear
error that says what went wrong, which issue, PR, or checkout was affected, and
what the user can do next if known. Do not add recovery logic for rare cases
that a person or the coding agent can resolve.

## Dashboard session lifecycle

On start or attach, a responding dashboard identifies its own Zellij session and
TUI pane. Use that identity directly; do not reconstruct it from pane titles or
add a separate tab-ownership protocol. If no server responds, a launch inside a
valid Workdash session runs the TUI in the invoking pane without rearranging the
session. A launch from outside Zellij uses the `dashboard` tab of the
`workdash-<port>` session.

For layout restoration, the `dashboard` tab and its panes titled `workdash ...`
are reserved for Workdash. It may close or replace an exited reserved pane. Keep a
running assistant pane titled exactly `workdash assistant` without inspecting
its command; a renamed pane is user-managed state. Move unrelated panes to `user`
without killing them. Restore the TUI above the assistant as a 50/50 vertical
split, and leave work-group and item layouts intact. For ambiguous or
exceptional states, prefer a clear error over complex recovery heuristics.

## Session and host rules

**The Workdash TUI is intended for Zellij sessions created or recovered by its
launcher (Zellij 0.46.1 or later).** Hand-created sessions are not supported.
The TUI requires `WORKDASH_HOST` and the session name must match its port;
otherwise, start Workdash outside Zellij.

- The launcher chooses the address once from `--host HOST[:PORT]`,
  `WORKDASH_HOST`, or the default `127.0.0.1:8765`. Both explicit inputs are a
  usage error, and server addresses must be non-wildcard IPv4.
- The launcher sets `WORKDASH_HOST` for the TUI, assistant and future panes.
  The TUI never accepts `--host` or guesses. The session environment fixes the
  original address before any pane starts, including during resurrection.
  Zellij config and the default layout must not set `WORKDASH_HOST` or
  `WORKDASH_SESSION_ADDRESS`, including on reload. Custom socket settings
  belong in the launching terminal's environment: Workdash refuses Zellij config
  that would put its panes in a different socket namespace. Changing the socket
  namespace through a live config reload is unsupported. Workdash restores the
  saved layout instead of applying Zellij's configured default layout. Recovery
  still uses the real Zellij config, including its session serialization settings.
- The session is named `workdash-<port>`. An API answer permits attachment
  only when it serves that live local Zellij instance and the requested address
  is its primary address. If another session answers, Workdash refuses and
  identifies it. Secondary listeners are for client commands, not attachment.
- Workdash remembers the address after the dashboard quits. Records are
  scoped to the Zellij socket directory; on Linux, only the canonical
  `/run/user/<uid>/zellij` socket directory uses unscoped records. Old unscoped
  records cannot identify sessions using the Linux `/tmp` fallback; recover
  those sessions as if no record exists. The launcher can only restart an
  existing session at its recorded address. A legacy session with no record
  or original-address marker can still reopen from a running pane that
  inherited `WORKDASH_HOST`.
  This fallback accepts the matching name and address; it cannot tell such a
  legacy session from a hand-created session with the same name and setting.
  To restore an exited session without a record, run
  `zellij --layout-string 'layout {}' attach <session>` with both
  `WORKDASH_HOST` and `WORKDASH_SESSION_ADDRESS` set to the original address in
  the command's environment, using a Zellij config without conflicting address or
  socket settings. Both variables accept `HOST[:PORT]`. Alternatively, delete the
  saved session and start fresh.
- Concurrent dashboard restarts and layout repairs are not coordinated. A
  launcher refuses if it observes a changed address record, but does not
  reconcile duplicate tabs or assistant panes.
- Client commands may target any server. Their `--host` overrides
  `WORKDASH_HOST` only for that invocation.

Workdash is designed for localhost, LAN, or Tailscale use only. Its control API
is never called through an internet proxy: requests to a loopback address bypass
any environment proxy, and a redirect is always an error because the dashboard
API never redirects. Do not add proxy or internet-reachability handling.

## Workdir ownership

Workdash exclusively manages its configured workdir, including the clones,
checkouts, and worktrees inside it. External creation or structural changes
are unsupported. If an operation encounters an unexpected state, report a
clear error. Do not add checks just to detect external changes or logic to
repair them.

Base clones are for repository maintenance only. Workdash runs all work on
items in dedicated worktrees, including every pane it launches for an item.
If a dedicated worktree cannot be prepared, report the error; never use the
base clone as a fallback.

Only one Workdash process may use a workdir at a time. Workdash does not
detect or coordinate multiple processes sharing a workdir.

Use the user's Git and `gh` configuration. Report configuration errors rather
than working around them.

Actions that need a worktree share checkout lookup and creation. One
process-wide lock keeps concurrent setup from writing to the same clone or
worktree. Recheck under the lock and return only a ready checkout; roll back
failed setup without removing local changes, including ignored files, from a
persistent checkout. Concurrent setup waits for the lock even across repositories.
Release the lock before refreshing an existing checkout or running the action.
Passive file reads do not create or lock a checkout and may see incomplete files.

Git checkout hooks are supported on a best-effort basis. Hooks must not wait
for a response from the Workdash dashboard while checkout setup is in progress.
