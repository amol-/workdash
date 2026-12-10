Pick a GitHub issue. Work on it yourself, hand it to an agent you already use, or step into that agent’s checkout and take over. Workdash brings issues and pull requests from across your repositories into one terminal dashboard, so you can go from finding work to reviewing the change without losing track of the issue that started it.

## The work is the thing worth organizing

An agent session tells you what one worker is doing. Workdash starts with a different question: what needs your attention? A bug in one repository, a teammate’s review request in another, and a pull request you’re waiting on can all appear in the [same queue](work.html). You can read the discussion, ask for a briefing, or start working from the item itself.

## Give the team a shared memory

A chat can explain what an agent tried. The issue and pull request tell the team why the work exists, what changed, and what still needs review. If you record a decision on an issue and a review finding on its pull request, a teammate can pick up the change tomorrow without your chat history or Workdash installed. An exchange that stays in the terminal isn’t part of that shared record.

Where [Beads](https://github.com/gastownhall/beads) gives agents a dedicated task database and persistent memory, Workdash uses GitHub as the source of truth for tracked work. If your team already plans and reviews there, there’s no second tracker to keep in sync. The tradeoff is that Workdash relies on GitHub rather than offering an offline issue tracker.

## Run the work that’s ready

GitHub already gives you sub-issues, blockers and agent assignment. Workdash uses those relationships to find work your local agents can pick up. Say an exporter and a test fixture can be built independently, but the importer needs the exporter’s format. Keep the goal in the parent issue and record the actual dependency in GitHub. Start the independent work in separate checkouts without putting the blocked importer in the queue of ready work.

## Follow the work past the first PR

[Orca](https://orca.dev/docs/cli/orchestration) groups workers around runs with structured questions and completion reports. Workdash organizes follow-up around the GitHub issue and PR instead. If checks fail or review calls for changes, [autodispatch](agentic.html), Workdash’s supervised coding mode, can send an agent back to the existing PR instead of starting from scratch.

You can delegate a clearly scoped issue, run separate sessions for independent work, or keep the agent interactive throughout. Each autodispatch session handles one item at a time. Manual merge lets you keep the final decision; automerge is optional.

## One issue, several changes

The demonstration follows a small command-line project created for the recording. Its goal is to make release artifacts inspectable offline: record a directory in a manifest and detect changes to its contents.

<div class="video-demo">
  <div class="video-frame">
    <iframe src="https://www.youtube-nocookie.com/embed/rKMsjjO_gmg" title="Workdash: your GitHub work and AI agents together in your terminal" allow="encrypted-media; picture-in-picture; fullscreen" allowfullscreen referrerpolicy="strict-origin-when-cross-origin"></iframe>
  </div>
  <p>The video is edited across takes, with compressed time and generated graphics and music. Loading this page connects to YouTube. <a href="https://www.youtube.com/watch?v=rKMsjjO_gmg">Watch on YouTube</a>.</p>
</div>

The agent breaks the parent issue into five native GitHub sub-issues: recording, verification, comparison, policy checks and summaries. The recording shows two separate autodispatch sessions, a pull request, a posted agent review comment and a way to try changes before merging. The demo pull requests were unmerged at the time of the cut. The GitHub comment is genuine, although its API readback is presented as a formatted terminal display. The analysis and earlier review context shown alongside new runs were prepared earlier; they are not evidence that those runs produced them.

<details>
<summary>Video transcript</summary>

<p>The video has instrumental music and no narration. This text describes the on-screen actions and results; private repository addresses are omitted. The video is edited across takes and compresses time.</p>

<p><strong>00:00 — Triage.</strong> The dashboard combines issues (IS), your pull requests (PR), review requests (RV) and tracked pull requests (VR) in one queue. Active autodispatch sessions appear at the top; a green tick indicates passing checks. Magenta marks autodispatch work and cyan marks an issue with sub-issues. The user selects View to read an issue in the terminal while the dashboard remains visible.</p>

<p><strong>00:24 — Split.</strong> The video contrasts Code, for collaborating with an agent, with autodispatch, a separate autonomous action. An agent splits the parent goal, making release artifacts inspectable and enforceable offline, into five native sub-issues: record a directory as a versioned SHA-256 manifest; verify a directory against a manifest; compare manifests; enforce path-based release policies; and summarize a manifest offline. The parent’s issue tree shows all five; recording already has a pull request with passing checks but no review decision, while the other four are shown as ready.</p>

<p><strong>00:48 — Run.</strong> Two separate autodispatch sessions for issues #4 and #6 appear in one Zellij view. A later screen shows pull request #10 for the release-policy check. Its agent reports a <code>check MANIFEST RULES</code> command: exit 0 for a pass, 1 for policy violations and 2 for invalid input. The report says 52 local tests passed and the GitHub test check succeeded. The pull request is not merged.</p>

<p><strong>01:04 — Understand and review.</strong> Earlier analysis for pull request #10 remains visible while a new run is underway. The user inspects the changed files and diff, then earlier review feedback while a new review runs. These earlier materials are context, not output attributed to the new runs.</p>

<p><strong>01:25 — Review finding.</strong> An agent posts an inline finding on pull request #10: duplicate manifest paths can hide an oversized file because only the last size is retained. For two entries for the same path with sizes 100 then 0, a maximum-size rule of 0 passes; reversing the entries fails. The comment recommends rejecting duplicate paths or checking every entry, and adding a regression test. A formatted GitHub API readback shows the posted comment. A separate review later reports no new major findings, 52 passing tests and an approval; it does not duplicate the existing finding.</p>

<p><strong>01:50 — Verify.</strong> The user tries the release-policy change in its worktree, a dedicated checkout before merge. The displayed command and results are:</p>
<pre><code>$ treeproof check release.json rules.json
Exit: 0  (policy passed)

# Add a temporary build file, then record again.
$ treeproof check release.json rules.json
forbidden pattern '*.tmp' matched: 'build.tmp'
Exit: 1  (policy violation)</code></pre>

<p><strong>01:58 — Ask an assistant.</strong> An assistant using the workdash-control skill reports that issue #2 is ready for review and issues #3–#6 are unstarted implementation work; it says nothing was launched or changed. A follow-up request is typed but not submitted. The final card reiterates that this is a real demo edited across takes and the demo pull requests remain unmerged.</p>

</details>

## Review the change, not the agent’s report

An agent saying “tests passed” is a starting point, not the end of review. From the pull request, [read the diff and GitHub checks](review.html), ask another agent for a second look, or try the change in its checkout. In the demo, the policy check passes its tests, but review finds that duplicate paths can hide an oversized file. That finding goes on the PR, where the next reviewer can see it.

## Step into the checkout yourself

Workdash can open an agent in a dedicated checkout without making that checkout an agent-only workspace. If you spot a problem, join the live terminal conversation, open the same files in your editor, or run the test yourself in a shell. You don’t need to start a new session or copy the changes somewhere else just to take over. Git worktrees separate checkouts; they are not security sandboxes.

## Keep the agents and tools you already use

Use Claude Code to brief you on an issue, Codex or pi to implement it, or skip the agent and edit it yourself. Workdash passes instructions as text and lets you read what the agent prints. A compatible terminal agent doesn’t need a Workdash-specific plugin, and changing agents doesn’t change where the issue, discussion or review lives.

## Give a script or assistant the same controls

The [Workdash command line](control.html) lets an assistant find ready issues, start a session, read its output and send input. For example, ask an assistant to find the next unblocked issue and start a worker, then open the dashboard to follow or steer that same session. The assistant doesn’t need its own copy of the task list or a separate set of terminals.

## Start with one issue

You can build pieces of this workflow yourself with GitHub’s CLI, Git and a terminal multiplexer. Workdash connects them around the issue so you don’t have to maintain the mapping from issue to checkout, running agent and pull request as work moves along. Start with one issue and a tool you already use; automate more only where it helps.

[Install Workdash](index.html#install) · [Source code](https://github.com/amol-/workdash)
