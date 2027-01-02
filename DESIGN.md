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
session. A newly created session starts in `dashboard`; a restart from outside
Zellij uses the active tab or the first available tab when detached.

Workdash identifies the assistant by its recorded pane ID and launch tag so a
recycled ID cannot select another pane. Leave a matching pane in place, even if
renamed or in another tab. Otherwise, open the assistant in the TUI's tab and
close it when its command exits. Aim for a vertical 50/50 split in a clear tab.
Use a floating pane and warn when tiling would rearrange other panes. Warn
and skip insertion in fullscreen. Never move or close other panes as part of
layout restoration.

## Autodispatch state machine

Autodispatch starts at `checking`. A pass normally returns to `checking`;
a terminal outcome ends the session instead. **Nothing dispatchable** means
the session cannot start more work now, not necessarily that every issue is
closed.

A **stage** says what the session is doing. Its **status** is normally
`running`. Brackets mark terminal outcomes: the session will not retry.

```text
start → checking
           ├─ code needed               → developing → review decision
           ├─ PR needs no coding        → review decision
           ├─ deferred for observed CI  → pause → checking
           ├─ another session has work we need
           │    └─ queued → pause → checking
           │         └─ 24-hour limit reached → [finished: gave up waiting]
           ├─ dependency is open but not dispatchable → [finished: blocked by issue]
           └─ nothing else can start    → [finished: nothing dispatchable]

review decision
           ├─ usable approval and automerge on → merge check
           └─ reviewing → automerge on  → merge check
                        → automerge off → checking

merge check
           ├─ not yet ready             → waiting ┬─ automerge on  → merge check
           │                                      └─ automerge off → checking
           ├─ fresh review needed       → reviewing
           ├─ ready with prior approval → awaiting_merge → merge → checking
           └─ ready after fresh review  → merge → checking

Resumed PR merged but linked issues do not close in time → [finished: closure timeout]

New dependencies, repairs, or an existing pane finishing → checking
Unresponsive pane: running → blocked → activity → running (same stage)
Any active stage: stop → [stopped]    error that ends the run → [failed]
```

### Active stages and statuses

- **`checking`** — pick a ready issue or resume a PR. When using observed
  checks because required checks are unknown, pending or unknown CI can defer
  the PR during work selection. If nothing else is ready, pause and repeat
  work selection.
- **`queued`** — another session is working on a sub-issue or dependency we
  need. Both stage and status say `queued` during the pause. Retry from
  `checking`, not from the point where the other session left off. Poll every
  five minutes for the first hour, every ten minutes until hour four, then
  hourly until the 24-hour deadline.
- **`developing`** — wait for a coding pane to close. If the pane was already
  running or new dependencies appeared, return to `checking` instead of review.
- **`reviewing`** — an agent reviews the PR. With automerge on, the session
  can merge the reviewed commit directly. Otherwise it returns to `checking`.
- **`waiting`** — after a fresh review or when relying on an existing approval,
  pause if the same PR is not ready to merge. This retries merge readiness,
  not work selection. If automerge is disabled, return to `checking` instead.
- **`awaiting_merge`** — the session is about to merge using an existing
  approval instead of a fresh agent review.

**`blocked`** replaces the displayed `running` status when a supervised pane
stops responding. The stage stays the same. Pane activity restores `running`.

### Terminal statuses

- **`finished`** — the session ended normally, with outcomes including:
  - **Nothing dispatchable** (“No work available to dispatch”): no eligible
    work remains and there is nothing to wait for. For example, an approved
    PR may still be open because automerge is off.
  - **Blocked by issue**: an open dependency prevents work on the selected
    issue. The session names the dependency and ends, unlike a `blocked` pane.
  - **Gave up waiting**: the queue wait limit expired. The session names the
    work it was waiting for.
  - **Linked issues did not close**: after merging a resumed PR, wait up to
    a minute for GitHub to close its linked issues. If they remain open,
    finish and ask the user to rerun rather than dispatching duplicate work.
- **`stopped`** — someone requested a stop, including while queued or blocked.
- **`failed`** — an error ended the session. For example, the same issue was
  selected too many times in a row.

### Pane supervision

Two independent mechanisms observe coding panes:

- A **supervisor** (`AutocloseSupervisor` in `autoclose.py`) watches individual
  panes. When a pane has been idle long enough and GitHub reports the work
  finished, it closes the pane. When GitHub reports more work is needed, it
  sends the agent a new instruction instead. When it detects a merge that
  happened after pane launch, it closes the pane without waiting for idle.
  An older merge does not close the pane. A pane that becomes unresponsive
  after repeated reminders is marked blocked.
- The **session** (`_AutodispatchSession` in `autodispatch.py`) polls Zellij to
  detect when a pane it launched or is waiting on has disappeared. It requires
  the pane to be absent across consecutive polls before treating it as finished,
  to tolerate transient listing gaps.

The supervisor decides when to close a pane. The session checks for
its disappearance independently, but pauses those checks while the supervisor
reports its own pane as blocked. A resumed checkout scan respects an
active pane claimed by this server (supervised, deliberately released alive,
or launched manually here). It closes an orphaned agent pane rather than
waiting for unsupervised work to finish.

### Work actions versus stages

`WorkAction` (in `work_state.py`) classifies work, not the session's current
stage. For an open PR, known repairs take precedence over pending or unknown
CI, then approval determines the action. The session checks merge readiness
separately, including whether GitHub has confirmed mergeability.

| Work action | Meaning |
| --- | --- |
| `implement` | Issue has no PR yet; needs initial development. |
| `address_review`, `fix_merge_conflicts`, `fix_ci` | PR needs repairs. Drives a developing pass or an idle-pane nudge. |
| `awaiting_ci` | CI is pending or unknown and no repairs are needed. This classification does not by itself defer review. |
| `awaiting_review` | Not approved, with no known repairs or CI hold. |
| `awaiting_merge` | Approved, with no known repairs or CI hold. |
| `merged`, `closed` | PR lifecycle ended. |

### Corner cases and recovery

**Changed review snapshot.** If the head commit or base branch changes after
an agent review, return to `reviewing` for the new snapshot before merging.
Repeated changes end the session with `failed`. When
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
than working around them. Workdash can relocate its managed clones, so Git
configuration that depends on their local paths (such as `includeIf.gitdir`)
is not supported.

Actions that need a worktree share checkout lookup and creation. One
process-wide lock keeps concurrent setup from writing to the same clone or
worktree. Recheck under the lock and return only a ready checkout; roll back
failed setup without removing local changes, including ignored files, from a
persistent checkout. Concurrent setup waits for the lock even across repositories.
Release the lock before refreshing an existing checkout or running the action.
Passive file reads do not create or lock a checkout and may see incomplete files.

Project chat uses a dedicated detached checkout under `workdir/chats/` and an
independent backing clone under `workdir/chats/base/`, both keyed by normalized
GitHub shorthand or the exact Git locator. This can duplicate cloning and storage
rather than inferring URL equivalence or sharing refs with item work.

Chat's read-only instruction is a prompt, not a sandbox. A live pane is reused
in place by its exact launch title, without Git activity. If another live pane
occupies the checkout, close it or restore the original chat title before retrying.
A new pane fetches remote `HEAD` before replacing the old snapshot. Modified,
untracked, or ignored files block replacement; commits made in chat are not preserved.
`launched` means the pane opened, not that the configured agent started or is still running.

Chat requests serialize pane lookup through launch in this dashboard, not
across processes or against pane changes in Zellij. A pane that exits during
lookup or is not visible yet can defeat reuse; do not add launch tracking to
close that race. A first clone can delay other control requests on that
listener and checkout setup elsewhere; chat does not start a background job.

Git checkout hooks are supported on a best-effort basis. Hooks must not wait
for a response from the Workdash dashboard while checkout setup is in progress.
