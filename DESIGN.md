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

- The Zellij session name of a Workdash dashboard is a function of the control
  address alone: `session_name_for_address(host, port)` returns `workdash-<port>`
  (`workdash-8765` for the default address). Workdash only ever attaches to a
  session with its own derived name; a server answering at the resolved address
  with a different session name is foreign and is never attached to, and no
  name-similarity heuristics are used.
- Discovery on rerun probes the resolved address with `probe_dashboard_session`.
  An answer matching the derived name attaches to that session; any other answer,
  or none, runs the normal start flow (attaching to the existing `workdash-<port>`
  session including EXITED resurrection, or creating it via the generated layout).
  If a foreign server holds the port, the new dashboard's bind fails with the
  usual in-use guidance.
- `WORKDASH_HOST` is always set by Workdash for the Zellij sessions it creates
  (in its own environment before `execvp(zellij ...)`), so the Zellij server and
  every pane inherit the resolved address. That environment variable is how panes
  find the dashboard they belong to.
- A plain `workdash --host HOST[:PORT]` start behaves like setting `WORKDASH_HOST`:
  the server binds there. Because the address is then propagated as
  `WORKDASH_HOST`, a plain-start `--host` is IPv4-only, exactly like
  `WORKDASH_HOST` (DNS hostnames remain available to client-command `--host` and
  extra listeners). Giving both `--host` and `WORKDASH_HOST` for the interactive
  start is a clear error.

Workdash is designed for localhost, LAN, or Tailscale use only. Its control API
is never called through an internet proxy: requests to a loopback address bypass
any environment proxy, and a redirect is always an error because the dashboard
API never redirects. Do not add proxy or internet-reachability handling.
