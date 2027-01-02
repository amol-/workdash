Your agent opened the pull request. Then a check failed. Workdash can send the agent back to fix it without you watching GitHub or typing “continue.”

## The work that starts after the agent says “done”

You ask an agent to fix an issue. It writes the patch, runs the local tests, opens a pull request, and stops. Ten minutes later, a check fails on a Python version it didn’t test. By morning, someone has left a review comment and another change to `main` means the branch no longer merges cleanly.

None of that is especially hard to handle. But someone has to notice each change, work out what it means, find the right checkout, and send the agent back to the same pull request. “Continue” is the smallest part of that job. Keeping GitHub and the agent in sync is the part that keeps you at the keyboard.

[Autodispatch](agentic.html) takes over that follow-up. Give it a GitHub scope, such as one issue or a repository. It picks work that’s ready, launches the agent in a dedicated checkout, and follows the pull request (PR) tied to the issue. If there’s already a PR to work on, it can pick up where you left off rather than start another branch and PR.

[![The Workdash dashboard tracking an active autodispatch session](img/supervision-autodispatch.png)](img/supervision-autodispatch.png)

*The dashboard’s progress row shows issue #42 in development. This is a real Workdash session using a staged issue and coding agent.*

## What you no longer have to keep checking

[![Autodispatch decision diagram: leave an active agent alone; wait for pending checks; nudge on missing PRs, failed checks, conflicts, and review feedback; follow dependencies; keep unpublished work open; close clean finished panes.](img/supervision-decisions.svg)](img/supervision-decisions.svg)

- **“Did it actually open the PR?”** If the issue is still ready but GitHub shows no linked PR, Workdash reminds the agent to finish and publish. If the work was split into sub-issues or is now blocked by another issue, it can close the idle pane and let the next dispatch look for ready work instead of pushing on the wrong issue.
- **“Are checks still running, or did something fail?”** Pending checks aren’t a reason to interrupt. If checks fail, the nudge includes their names and asks the agent to inspect the logs, fix the problem on the existing branch, and verify the checks on the new commit. You don’t have to paste a job name into chat or keep refreshing the checks tab.
- **“Did the base branch move?”** Workdash acts on a conflict GitHub reports, not simply because `main` received another commit. The nudge includes the base branch and its commit, and asks the agent to integrate the changes and verify that the same PR now merges cleanly.
- **“Did anyone ask for changes?”** For actionable review feedback, the nudge carries the author and link. It asks the agent to read the feedback, fix valid findings or explain disagreements in the relevant thread, and verify the updated PR. You don’t have to relay the reviewer’s comments to the terminal.

## The nudge is a handoff, not a ping

[![An agent pane receiving a Workdash instruction tied to the failing check on its pull request](img/supervision-nudge.png)](img/supervision-nudge.png)

*The highlighted excerpt is the actual nudge Workdash sent in the demo. The staged GitHub response reports a failed `test (3.12)` check. Workdash passes the check name, pull request URL, and failing commit to the agent without anyone typing into the pane. The demo uses shorter waits than a normal session.*

The [`AutocloseSupervisor`](https://github.com/amol-/workdash/blob/main/src/workdash/autoclose.py) checks supervised panes every 30 seconds. A pane becomes eligible for follow-up after three minutes without new output or a Workdash message. The full GitHub state check normally runs at five-minute intervals once it starts. Workdash checks the pane again before sending anything: if the output has changed, it leaves the agent alone. It also avoids repeating the same PR nudge when the relevant GitHub state hasn’t changed.

The [instruction template](https://github.com/amol-/workdash/blob/main/src/workdash/prompts/action_block.txt) can combine problems. If GitHub reports both a failed check and a conflict, the same message can name the check and the exact base commit. It tells the agent to push to the existing PR branch and verify the result there. If a later pass needs a fresh coding pane, the session can brief the new agent on the same PR. The job lives on GitHub, not in one agent’s chat history.

That’s what makes leaving a session running overnight useful. A check can finish after you leave, and a failure can get another pass before you’re back. In the morning, you can have a PR to review instead of a terminal waiting for instructions. If the agent couldn’t finish, you can see what still needs attention.

## When Workdash stops instead of pushing harder

Silence is a clue, not proof that the agent is stuck. When an unchanged pane still has no linked PR, or the PR looks finished but the checkout still holds unpublished work, Workdash sends up to three reminders before reporting the activity as blocked. You can see why in [`workdash info`](control.html#cli), then step into the pane if you need to supply context. New output lets supervision resume.

Workdash keeps the pane open when unpublished work prevents completion. A green check on GitHub doesn’t mean the edits or local commits in the checkout are safe to discard. If state checks themselves fail, Workdash waits longer between retries instead of guessing what the agent should do.

If the PR is ready for review or merge and the checkout has no unpublished work, Workdash can close the idle coding pane. If someone closes the PR without merging it, Workdash leaves the pane open and stops supervising it rather than treating the closure as success or trying to reopen the work on its own.

## You still decide what ships

Autodispatch can hand a clean PR to a review agent without launching another coding session. Review is a separate step, not something Workdash infers from green checks. By default, merging is still the human reviewer’s job. If you opt into `--automerge`, Workdash can merge after review, but it checks that the reviewed commit is still the PR’s current commit, that checks pass or are confirmed absent, that GitHub reports it mergeable, and that no actionable review feedback remains. If a new commit lands or a reviewer asks for changes while the session is waiting to merge, it doesn’t merge on the strength of the old result.

Try [`workdash autodispatch owner/repo#42`](control.html) with a well-scoped issue and leave automerge off. Let Workdash handle the failed checks, branch conflicts, and review handoffs. Come back to review the change, not to ask the agent to keep going.
