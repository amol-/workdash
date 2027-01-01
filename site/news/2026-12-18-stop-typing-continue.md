Tired of telling your agent “continue”? Workdash checks what the pull request still needs and sends the next instruction when the agent goes quiet.

## Follow the work past the first pull request

[Autodispatch](agentic.html) picks ready work from the GitHub scope you give it and starts an agent in a dedicated checkout. When the agent opens a pull request, Workdash follows that PR: are its checks passing, does it merge cleanly into the base branch, and is there review feedback to address?

## A quiet terminal isn’t a finished job

[`AutocloseSupervisor`](https://github.com/amol-/workdash/blob/main/src/workdash/autoclose.py#L58) checks each supervised terminal pane on a 30-second loop. After three minutes without new output or a Workdash message, the pane is eligible for a nudge. The supervisor’s `_decide` method looks up what GitHub says is left: implement the issue, fix CI (automated checks), resolve merge conflicts, or address review feedback. If the checks are still running, it waits. If there’s nothing left for the agent to do and the checkout has no unpublished work, it can close the idle pane.

That’s what lets you leave the session running overnight. If a check fails after the agent goes quiet, the next state check can send the agent back to the same PR without you typing “continue.” You can come back to a PR ready for review instead of an agent waiting for you to point out the failure.

## Send the failure, not “continue”

[`render_autonomous_work_instruction`](https://github.com/amol-/workdash/blob/main/src/workdash/work_instruction.py#L100) fills in the [instruction template](https://github.com/amol-/workdash/blob/main/src/workdash/prompts/action_block.txt) with facts from GitHub. A nudge can name the failing checks, identify the head and base commits, or point to actionable review feedback by author and URL.

For example, instead of “continue,” the agent might get: “Your current commit fails `test (3.12)`. The PR also conflicts with `main` at `<base-sha>`. Fix the failing check, integrate the base changes, and push to the existing PR branch. Verify the checks and mergeability on the new commit.”

## Know where the loop stops

Silence is a clue, not proof the agent is stuck. If no linked PR appears or a finished PR’s checkout still holds unpublished work, the supervisor limits its reminders and reports the activity as blocked rather than repeating the same request forever. It keeps the pane open when unpublished work prevents completion, so you can inspect local edits or unpushed commits.

## Keep the merge decision

By default, the reviewer still decides when to merge. Add `--automerge` to the [autodispatch command](control.html) and Workdash can merge after review if GitHub reports the reviewed commit is still the PR’s current head, checks pass or are confirmed absent, the PR is mergeable, and there’s no outstanding review feedback. The point is to stop babysitting the terminal, not to stop reviewing the change.
