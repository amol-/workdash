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

The video has instrumental music and on-screen text, with no spoken narration. It shows the dashboard's issue and pull request queue, then opens an issue while the dashboard remains visible. It contrasts interactive coding with a separate autodispatch action. An agent creates five sub-issues, shown in a diagram and in the parent issue's tree. Two autodispatch sessions run in one Zellij view. The video shows an unmerged pull request, earlier analysis, a diff, earlier review feedback, a real agent review and its GitHub comment. It then tries a change in its worktree and shows an assistant answering questions about the workspace. A follow-up request is typed but not submitted. The final card says the demo is edited across takes and its pull requests remain unmerged.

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
