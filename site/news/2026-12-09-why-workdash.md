Software work is organized around issues, branches, tests and pull requests. Coding agents often organize it around conversations. Workdash brings those workflows together: the work item, not the agent session, is the unit of the workspace.

## The work is the thing worth organizing

When an agent opens a terminal, it is easy to see what it is doing right now. It is harder to answer a different set of questions: Why is it doing that? What other work depends on it? Which changes are ready to review? What happens if a developer decides to implement part of the task instead?

Those questions existed before coding agents. An issue captures intent. A branch contains a change. A pull request brings the intent and change together, along with discussion, tests and review. There is no need to replace that model simply because an agent does some of the implementation.

Workdash starts with issues and pull requests rather than a list of AI conversations. An issue can lead to reading the discussion, requesting an analysis, opening a shell, launching an agent or inspecting a diff. Those are different ways of working on the same thing.

## One issue, several changes

The demonstration follows a small command-line project created for the recording. Its goal is to make release artifacts inspectable offline: record a directory in a manifest and detect changes to its contents.

<div class="video-demo">
  <div class="video-frame" id="workdash-video">
    <button type="button" id="play-workdash-video">Play the Workdash demonstration</button>
  </div>
  <p>The video is edited across takes, with compressed time and generated graphics and music. Playing it connects to YouTube. <a href="https://www.youtube.com/watch?v=rKMsjjO_gmg">Watch on YouTube</a>.</p>
</div>
<script>
document.getElementById('play-workdash-video').addEventListener('click', function () {
  const frame = document.createElement('iframe');
  frame.src = 'https://www.youtube-nocookie.com/embed/rKMsjjO_gmg?autoplay=1';
  frame.title = 'Workdash: your GitHub work and AI agents together in your terminal';
  frame.allow = 'autoplay; encrypted-media; picture-in-picture; fullscreen';
  frame.allowFullscreen = true;
  frame.referrerPolicy = 'strict-origin-when-cross-origin';
  this.replaceWith(frame);
  frame.focus();
});
</script>

The agent breaks the parent issue into five native GitHub sub-issues: recording, verification, comparison, policy checks and summaries. The recording shows two separate autodispatch sessions, a pull request, a posted agent review comment and a way to try changes before merging. The demo pull requests were unmerged at the time of the cut. The GitHub comment is genuine, although its API readback is presented as a formatted terminal display. The analysis and earlier review context shown alongside new runs were prepared earlier; they are not evidence that those runs produced them.

The point is not how many agents can run simultaneously. When a task is really several useful pieces of work, an agent can create native sub-issues instead of keeping the breakdown in a transient conversation or private task board. Real prerequisites can be recorded as dependencies, while independent work remains eligible to pick up.

Workdash can discover the next eligible issue, launch a coding session in a dedicated Git worktree and follow the resulting pull request. The original issue continues to describe the broader goal. After the children close, the parent can be picked up again to verify that the pieces meet that goal.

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

## Keep the tools you already use

Workdash takes inspiration from composing tools with their own responsibilities. It uses GitHub to track work, Git worktrees to separate checkouts and Zellij to keep interactive terminal sessions available. Coding agents are configurable command-line programs rather than a chat interface implemented by Workdash itself.

A developer can choose Claude Code for one task, Codex or Pi for another, or open a shell and write the code manually without changing how the task is tracked. The agent's terminal is available for guidance; the same checkout can be inspected or opened in an editor. Worktrees separate working files and branches, but they are not security sandboxes: agents retain the permissions of their environment.

Not every coding CLI behaves identically, and Workdash cannot recover every failed session. GitHub stores durable issues, relationships and pull requests; local configuration, cached analyses and live session state also exist. A Zellij session can survive detachment, but live Workdash supervision is not a guarantee of recovery after restart.

## The same interface is available to agents

Workdash is a terminal application, but it also exposes commands for development operations. A script or coordinating agent can discover ready work, start a session, read its terminal output or send input. These examples use hypothetical issue numbers and a pane ID:

```sh
workdash ready owner/repo#42
workdash code owner/repo#42 --agent pi
workdash info --json
workdash read terminal_3 --full
workdash write terminal_3 "Please check the error handling before opening a PR."
```

Use the pane ID returned by the real command. When a larger task is delegated through autodispatch, the launched agent is also instructed to split independently useful deliverables when needed:

```sh
workdash autodispatch owner/repo#42 --agent pi
workdash create owner/repo#42 --repo owner/repo \
    --title "Implement a manifest reader" --body-file task.md
workdash block owner/repo#44 --by owner/repo#43
```

These are illustrative commands, not a transcript. A parent relationship groups work; a blocker relationship determines execution order. Workdash uses those relationships to identify eligible tasks. Direct `code` launches do not themselves enforce readiness.

The commands available to a human operating the workspace are also available to an agent helping operate it. The [workdash-control skill](https://github.com/amol-/workdash/blob/main/skills/workdash-control/SKILL.md) describes that interface for coordinating agents.

## Choose how much to delegate

Some tasks are small enough to delegate. Others are poorly specified, depend on a design decision or need someone who understands the surrounding code. They need not require completely separate tools.

For an unfamiliar task, a developer might request an analysis first. For another, they might launch an interactive coding session and work alongside the agent. With clear scope and acceptance criteria, autodispatch can carry work through implementation and review, then pick up more work as it becomes eligible. Multiple independent scopes can run concurrently; one autodispatch session processes work sequentially.

Producing code quickly does not make review free. Workdash can show the diff, request another agent's review, and surface GitHub checks and feedback. A passing test run is evidence, not proof that the design is right. Autodispatch can address actionable review or CI problems; the developer chooses the review and merge policy. Autodispatch offers optional automerge. In manual merge mode a session can finish while work awaits merge, and the scope may need to be relaunched afterwards.

This is closer to a software atelier than a software factory: tools can do substantial work independently, but understanding, intervention and deliberate decisions remain part of the environment.

## Why not just use a terminal multiplexer and a few scripts?

You can. That is a reasonable approach, and Workdash deliberately builds on those tools rather than replacing them.

The combination is finding actionable work, associating its checkout and session, avoiding another worker claiming the same checkout, reconnecting to the associated pull request, and bringing dependencies and review feedback into the workflow. Any one of those is possible to script; keeping them coherent as work evolves is the interesting part.

Workdash is not a universal platform for agent workloads. Its coordination is GitHub-centric, its interaction model suits people who like terminals, and it does not provide remote execution isolation. A graphical workspace, another tracker or a DIY setup may fit better. If you already use GitHub issues, pull requests and compatible CLI agents, Workdash aims to make those pieces feel like one environment.

## Try it

Workdash is GPL-3.0 open-source software written in Python. It runs on Linux and macOS, with Windows untested. It requires Python 3.12 or newer, an authenticated GitHub CLI, Zellij and a compatible coding agent. Install it with:

```sh
uv tool install workdash
workdash
```

The setup wizard helps configure tools and repositories, and can install missing GitHub CLI and Zellij binaries. Start with ordinary issue triage and an interactive coding session; autonomous development is optional.

[Workdash documentation](index.html) · [Source code](https://github.com/amol-/workdash) · [Report a problem](https://github.com/amol-/workdash/issues)
