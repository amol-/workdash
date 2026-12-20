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

## Session and host rules

- Workdash names the Zellij sessions it creates using only the control address:
  `session_name_for_address(host, port)` returns `workdash-<port>`
  (`workdash-8765` for the default address). From outside Zellij, Workdash only
  attaches to a session with its derived name; a server answering at the resolved address
  with a different session name is foreign and is never attached to, and no
  name-similarity heuristics are used.
- From outside Zellij, discovery on rerun probes the resolved address with
  `probe_dashboard_session`. If the address does not identify the derived session,
  Workdash also tries the recorded address for that active session, if available.
  A matching HTTP response reuses the dashboard. If neither address confirms
  the session and the process that recorded its address is still alive, Workdash
  reports startup in progress or an inconclusive probe instead of starting
  another dashboard. A dead recorded process does not prevent a restart.
  Otherwise Workdash starts the dashboard in the existing `workdash-<port>` session
  (including EXITED resurrection) or creates the session via the generated layout.
  If a foreign server holds the port, the new dashboard's bind fails with the
  usual in-use guidance.
- Inside Zellij, a rerun reuses the dashboard already serving the current session,
  even if a different address was requested. Workdash probes the recorded
  address first, then applies the same rule if neither address confirms the
  session.
- `WORKDASH_HOST` is always set by Workdash for the Zellij sessions it creates
  so the Zellij server and every pane inherit the resolved address. That
  environment variable is how panes find the dashboard they belong to.
- A plain `workdash --host HOST[:PORT]` start selects the server's IPv4 bind
  address like `WORKDASH_HOST`; giving both is an error. Workdash-created sessions
  use the inherited address. In a foreign Zellij session, Workdash passes the
  effective bind address to the TUI as an argument so quitting into a shell
  does not change its environment. A new assistant receives the effective
  address without changing the environment of unrelated panes.
  DNS hostnames remain available to client-command `--host` and extra listeners.

Workdash is designed for localhost, LAN, or Tailscale use only. Its control API
is never called through an internet proxy: requests to a loopback address bypass
any environment proxy, and a redirect is always an error because the dashboard
API never redirects. Do not add proxy or internet-reachability handling.
