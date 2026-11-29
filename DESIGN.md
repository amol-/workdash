# Design direction

A change in an agent pane's content means the agent is doing work. Treat any
content change as activity and recovery from an idle or blocked state, regardless
of whether it followed human input or the agent resumed on its own. Do not try
to distinguish the cause of the change.

## Re-check instead of detecting completion

When the end state of a supervised loop is observable from outside, the loop
does not need to know whether the agent really finished. Autodispatch relies
on this: an open pull request that is mergeable, has passing CI and no
unresolved review threads is a checkable end state, so the loop simply
dispatches again and re-checks until that state holds, converging over time
regardless of what the agent did. If the only cost of a wasted cycle is time
or tokens, that cost is acceptable — do not add heuristics, completion
detection or harness plumbing to avoid it, and keep the implementation
simple.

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
