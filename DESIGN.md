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

**Workdash supports the TUI only in Zellij sessions created or recovered by
its launcher.** Hand-created sessions are not supported. The TUI uses the
inherited `WORKDASH_HOST` and does not independently verify who created the
session or set the variable. Without a session address, the TUI refuses to
start and tells the user to run `workdash` outside Zellij. It never guesses or
falls back to a default address.

- The launcher chooses the control address once: use `--host HOST[:PORT]` or
  `WORKDASH_HOST` (both require a non-wildcard IPv4 address), or default to
  `127.0.0.1:8765`. Providing both explicit inputs is a usage error.
- `session_name_for_address(host, port)` derives the exact session name
  `workdash-<port>`. The launcher probes the chosen address and attaches to a
  dashboard reporting that name. If another session answers, refuse and name
  the owner. If none answers and the derived session does not exist, create
  it with the startup layout. Restart an existing session (including EXITED
  recovery) from outside Zellij only if its recorded address matches. If the
  addresses differ, refuse and name both. If the address is unknown, refuse
  and tell the user to run `workdash` from a pane in that session that already
  inherited `WORKDASH_HOST`. The TUI records that inherited address; if it
  never registers, the address stays unknown. The record never chooses an
  address or authorizes attachment.
- The launcher sets `WORKDASH_HOST` in the environment of the Zellij session it
  creates or resurrects. The TUI reads that address and does not accept
  `--host`. The assistant, extra panes, and future tools running in the session
  inherit the same address; they must not guess or default to another one. The
  TUI refuses to start at an address that differs from the session's recorded
  address, even after the dashboard quits.
- Client commands are independent of session ownership. A client `--host` can
  target any server (including a DNS hostname), overriding `WORKDASH_HOST` for
  that invocation only.

Workdash is designed for localhost, LAN, or Tailscale use only. Its control API
is never called through an internet proxy: requests to a loopback address bypass
any environment proxy, and a redirect is always an error because the dashboard
API never redirects. Do not add proxy or internet-reachability handling.
