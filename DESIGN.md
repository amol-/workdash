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

## Autodispatch state machine

Autodispatch is a **converging loop**, not a fixed pipeline. Each iteration
re-selects what work is ready and drives it toward completion. A pane
disappearing ends a development pass; even a successful merge sends the session
back to look for more work. The loop repeats until no work remains in scope.

Two orthogonal dimensions describe a session:

- **`stage`** — what the session is currently doing (checking, developing,
  reviewing, waiting, awaiting_merge).
- **`status`** — the session lifecycle (running, queued, finished, stopped,
  failed). A session blocked by an unresponsive pane reports `blocked` as its
  status while remaining in its current stage.

```text
start → checking
           ├─ no ready work, CI pending → checking (poll)
           ├─ another session holds needed work → queued → checking (poll)
           ├─ no work left → [finished]
           └─ work dispatched → developing
                                  ├─ pane already existed → checking
                                  ├─ new dependencies appeared → checking
                                  └─ pane finished → review decision

review decision
           ├─ existing approval usable → merge check
           └─ otherwise → reviewing → merge check (or back to checking)

merge check
           ├─ not ready → waiting → merge check (poll)
           ├─ commit changed → repeat review
           ├─ repairs needed → checking
           └─ ready → merge → checking

Any stage: stop → [stopped];  unhandled error → [failed]
```

### Stages

- **`checking`** — select the next unit of work. Resume an existing PR if one
  is actionable, otherwise dispatch a ready issue. If nothing is ready but CI
  is still pending on work already in flight, wait and re-check. If another
  session holds work this scope depends on, queue briefly and retry.
- **`developing`** — a coding agent pane is active. The stage ends when the
  pane closes. If the pane already existed before this session launched it,
  the session returns to selection rather than proceeding to review. New
  sub-issues or blockers discovered during development also return to selection.
- **`reviewing`** — an agent reviews the pull request. Skipped when a usable
  approval already exists. Without automerge, a completed review returns to
  selection; with automerge it proceeds to the merge check.
- **`waiting`** — the merge check passed conditionally (e.g. CI still
  confirming) and the session pauses before retrying. Returns to the merge
  check, not to selection.
- **`awaiting_merge`** — readiness is confirmed and the merge is about to
  happen. After merging, the session returns to selection.

### Pane supervision

Two independent mechanisms observe coding panes:

- A **supervisor** (`AutocloseSupervisor` in `autoclose.py`) watches individual
  panes. When a pane has been idle long enough and GitHub reports the work
  finished, it closes the pane. When GitHub reports more work is needed, it
  sends the agent a new instruction instead. A merged PR closes its pane
  immediately. A pane that becomes unresponsive after repeated reminders is
  marked blocked.
- The **session** (`_AutodispatchSession` in `autodispatch.py`) polls Zellij to
  detect when a pane it launched has disappeared. It requires the pane to be
  absent across consecutive polls before treating it as finished, to tolerate
  transient listing gaps.

The supervisor decides *when a pane's work is done*; the session detects *that
the pane is gone*. They operate independently — the session does not wait for a
signal from the supervisor.

### Work actions versus stages

`WorkAction` (in `work_state.py`) describes what the work *needs*, not what the
session is *doing*. A pull request's action is derived from its GitHub state:
repairs take precedence over CI, which takes precedence over approval.

| Work action | Meaning |
| --- | --- |
| `implement` | Issue has no PR yet; needs initial development. |
| `address_review`, `fix_merge_conflicts`, `fix_ci` | PR needs repairs. Drives a developing pass or an idle-pane nudge. |
| `awaiting_ci` | Checks are pending. No repair needed; the session waits. |
| `awaiting_review` | No repairs, CI passing, no approval yet. Resume converts this to `review`. |
| `awaiting_merge` | Approved and ready. The action alone does not trigger a merge; the session's merge check does. |
| `merged`, `closed` | PR lifecycle ended. |

### Corner cases and recovery

The system handles exceptional situations by **converging back to a safe
state** rather than attempting perfect detection:

**Observation reliability.** Zellij listings and GitHub responses can be
temporarily incomplete. The session requires repeated confirmation before
treating a pane as gone. The supervisor rechecks pane identity and screen
contents before acting. A single missed observation never triggers a
transition.

**Work discovered mid-flight.** New sub-issues, blockers, or review feedback
appearing during development or merge send the session back to selection. The
current pass is abandoned; the next iteration picks up the new work.

**Concurrent modification.** If the PR head changes during review or merge,
the affected pass repeats. If another pane is found working on the same PR,
the session yields and returns to selection. If the head changes too many
times, the session fails rather than looping forever.

**Unresponsive panes.** A pane that stops producing output and ignores
reminders is marked blocked. The session surfaces the blockage. User input on
the pane clears the block.

**Unpublished work.** If the worktree holds unpushed commits, the supervisor
reminds the agent instead of closing the pane. Repeated reminders without
resolution block the pane.

**Supervision failures.** If GitHub or Zellij checks fail repeatedly, the
supervisor backs off exponentially. Past the longest retry interval, the pane
is declared stalled and left unsupervised.

**Identity loss.** If a supervised pane no longer matches its registered
session, ID, or title, the supervisor stops watching it without closing it.

**Give-up conditions.** A session queued too long behind another session's
work finishes with an explanatory outcome. An issue selected too many times
consecutively raises an error.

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
