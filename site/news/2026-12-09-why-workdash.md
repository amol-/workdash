Pick a GitHub issue. Work on it yourself, hand it to an agent you already use, or step into that agent’s checkout and take over. Workdash brings issues and pull requests from across your repositories into one terminal dashboard, so you can go from finding work to reviewing the change without losing track of the issue that started it.

## The work is the thing worth organizing

A chat can explain what an agent tried. The issue and pull request tell the team why the work exists, what changed, and what still needs review. When you record decisions in issues and findings on pull requests, that history is shared with everyone who has repository access. A teammate can pick up the work tomorrow without your agent’s chat history or Workdash installed. An exchange that stays in a terminal is not part of that shared record.

Where [Beads](https://github.com/gastownhall/beads) gives agents a dedicated task database and persistent memory, Workdash uses GitHub as the source of truth for tracked work. If your team already plans and reviews there, there’s no second tracker to keep in sync. The tradeoff is that Workdash relies on GitHub rather than offering an offline issue tracker.

## Follow the work past the first PR

GitHub already gives you sub-issues, blockers and agent assignment. Workdash connects that record to the agents and checkouts on your machine. Say one issue adds a file format and another depends on it. Workdash can pick up the unblocked issue, open an agent in a dedicated checkout, and follow the resulting pull request. If checks fail or review calls for changes, [autodispatch](agentic.html), Workdash’s supervised coding mode, can send an agent back to the existing PR instead of starting from scratch. You decide whether to merge yourself or enable automerge.

[Orca](https://orca.dev/docs/cli/orchestration) groups workers around runs with structured questions and completion reports. Workdash organizes follow-up around the GitHub issue and PR instead. You can steer a worker in its terminal while using GitHub checks and review comments to see what the change still needs.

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

## Keep your tools. Stay in the loop.

Give one agent the issue to brief you and another the job of writing the code. Workdash passes instructions as text and lets you read what the agent prints, so compatible terminal agents don’t need a Workdash-specific plugin. You can open the agent’s Git worktree—a dedicated checkout—in your editor, run the tests yourself, or take over. Worktrees are not security sandboxes.

The [same command line](control.html) is available to scripts and coordinating agents: they can find ready issues, start a session, read its output and send input. You don’t have to automate the whole project to use Workdash. Start with one issue and decide how much of the work you want to delegate.

[Install Workdash](index.html#install) · [Source code](https://github.com/amol-/workdash)
