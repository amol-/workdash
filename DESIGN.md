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
add a separate tab-ownership protocol. If no server responds, use the
`workdash-<port>` session and start the TUI using the existing startup checks.

The `dashboard` tab and its panes titled `workdash ...` are reserved for
Workdash. It may close or replace a reserved pane that is exited. Keep a running
assistant pane titled exactly `workdash assistant` without inspecting its
command; a renamed pane is user-managed state. Move unrelated panes to `user`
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

Workdash exclusively manages the clones, checkouts, and worktrees in its
configured workdir. External creation or structural changes are unsupported; unexpected checkout
state is an error, not something Workdash reconciles.

Only one Workdash process may use a workdir at a time. Concurrent processes
sharing one workdir are unsupported and unpredictable; Workdash does not detect
or recover from them. Workdash respects valid global Git and gh configuration
and reports invalid or unsupported configuration rather than working around it.

The checkout helpers serialize creation of clones, checkouts, and worktrees
within that process. A helper returns a location only once it is fully prepared;
callers do not coordinate or retry creation races themselves. Refreshing a
published checkout does not hold a creation reservation.

Git registration commands are serialized within a clone. Hooks that Git runs
as part of registration can delay other registration commands in that clone,
but not in another clone. Checkout and merge hooks that run after registration
or shared ref updates do not hold the registration guard.

When the source and linked worktree resolve different checkout hooks, Workdash
lets native `git worktree add` select and run them during registration. Shared
checkout hooks run outside the registration guard.

When a pre-existing PR branch has diverged from its head, Workdash keeps the
verified checkout and reports that reconciliation is needed before retrying.
