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

Autodispatch starts at `checking`. After each pass, even a successful merge,
it returns to `checking`. **Nothing dispatchable** means the session cannot
start more work now, not necessarily that every issue is closed.

A **stage** says what the session is doing. Its **status** is normally
`running`. Brackets mark terminal outcomes: the session will not retry.

```text
start → checking
           ├─ code needed               → developing → review decision
           ├─ PR needs no coding        → review decision
           ├─ waiting for CI results    → pause → checking
           ├─ another session has work we need
           │    └─ queued → pause → checking
           │         └─ wait limit reached → [finished: gave up waiting]
           ├─ known dependency blocks the issue → [finished: blocked by issue]
           └─ nothing else can start    → [finished: nothing dispatchable]

review decision
           ├─ usable approval and automerge on → merge check
           └─ reviewing → automerge on  → merge check
                        → automerge off → checking

merge check
           ├─ not yet ready             → waiting → merge check
           ├─ fresh review needed       → reviewing
           ├─ ready with prior approval → awaiting_merge → merge → checking
           └─ ready after fresh review  → merge → checking

New dependencies, repairs, or an existing pane finishing → checking
Unresponsive pane: running → blocked → activity → running (same stage)
Any active stage: stop → [stopped]    error that ends the run → [failed]
```

### Active stages and statuses

- **`checking`** — pick a ready issue or resume a PR. If work is waiting for
  observed CI checks and nothing else is ready, pause and check again.
- **`queued`** — another session is working on a sub-issue or dependency we
  need. Both stage and status say `queued` during the pause. Retry from
  `checking`, not from the point where the other session left off.
- **`developing`** — wait for a coding pane to close. If the pane was already
  running or new dependencies appeared, return to `checking` instead of review.
- **`reviewing`** — an agent reviews the PR. With automerge on, the session
  can merge the reviewed commit directly. Otherwise it returns to `checking`.
- **`waiting`** — pause before checking the same PR's merge readiness again.
  Unlike `queued`, this does not restart work selection.
- **`awaiting_merge`** — the session is about to merge using an existing
  approval instead of a fresh agent review.

**`blocked`** replaces the displayed `running` status when a supervised pane
stops responding. The stage stays the same. Pane activity restores `running`.

### Terminal statuses

- **`finished`** — the session ended normally, with one of three outcomes:
  - **Nothing dispatchable** (“No work available to dispatch”): no eligible
    work remains and there is nothing to wait for. For example, an approved
    PR may still be open because automerge is off.
  - **Blocked by issue**: an open dependency prevents work on the selected
    issue. The session names the dependency and ends, unlike a `blocked` pane.
  - **Gave up waiting**: the queue wait limit expired. The session names the
    work it was waiting for.
- **`stopped`** — someone requested a stop, including while queued or blocked.
- **`failed`** — an error ended the session. For example, the same issue was
  selected too many times in a row.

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

The supervisor decides when to close a pane. The session checks for
its disappearance independently, but pauses those checks while the supervisor
reports the pane as blocked.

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

**Changed commit.** If the PR changes after an agent review, review the new
commit before merging. Repeated changes end the session with `failed`. When
relying on a prior approval, a changed commit or lost approval can fail the
session immediately.

**Unpublished work.** If the worktree holds unpushed commits, the supervisor
reminds the agent instead of closing the pane. Repeated reminders without
resolution block the pane.

**Supervision failures.** If GitHub or Zellij checks fail repeatedly, the
supervisor waits longer between attempts. It reports stalled supervision
but keeps retrying.

**Identity loss.** If a supervised pane no longer matches its registered
session, ID, or title, the supervisor stops watching it without closing it.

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
