An agent analyzes a GitHub issue. You read the analysis in Joplin and leave a note with one more thing to verify. When you open the issue’s coding pane, the agent can pick up that note without you having to paste it into the chat. That’s the Workdash–Joplin loop in both directions.

## A shared notebook for each repository

[Joplin](https://joplinapp.org/) is a Markdown note-taking app with notebooks, desktop and terminal interfaces, and synchronization. Workdash serves its repository knowledge through WebDAV, a protocol Joplin already knows how to sync. No Joplin plugin is needed.

Under the `Workdash` notebook, look for `owner__repo`: Joplin shows `amol-/workdash` as `amol-__workdash`. The `analyses` subnotebook contains read-only analyses and review documents. The `notes` subnotebook syncs in both directions, even if the repository has no analysis yet. A `memory` subnotebook is also shown when the repository already has a memory directory; sync does not generate or consolidate memory.

## Set up a dedicated Workdash profile

Never point an existing personal Joplin profile at Workdash. Use a fresh, dedicated profile, with note history disabled and encryption left off. The endpoint is **unauthenticated plain HTTP**: use it only on localhost or a trusted LAN. The default URL is `http://<host>:8765/webdav/`; substitute your actual Workdash address if it differs.

**Desktop (tested on Joplin 3.7.27):** Choose **File → Switch profile → Create new profile** and name it `Workdash`. In **Tools → Options → Note History**, turn off **Enable note history**. Under **Synchronization**, choose **WebDAV** and enter the URL. If the desktop client asks for a username and password, use placeholders such as `workdash` and `unused`. They do not authenticate the connection. Save the settings and click **Synchronize**.

**Terminal (tested on Joplin 3.7.1):** Pass `--profile` before the command each time. Use a path that does not contain existing Joplin data. The example uses a Workdash dashboard running on the same machine:

```bash
profile="$HOME/.config/joplin-workdash"
joplin --profile "$profile" config revisionService.enabled false
joplin --profile "$profile" config sync.target 6
joplin --profile "$profile" config sync.6.path http://127.0.0.1:8765/webdav/
joplin --profile "$profile"
```

In the terminal UI, type `:sync` and press Enter. See also Joplin’s [profile guide](https://joplinapp.org/help/apps/profiles/) and [terminal guide](https://joplinapp.org/help/apps/terminal/).

## From issue analysis to Joplin

Run `workdash analyze 'amol-/workdash#493'`, or select the issue and use the dashboard’s Analyze menu. In this example, the agent looked at [a pane launch failure](https://github.com/amol-/workdash/issues/493): Zellij can remove a group tab just before Workdash tries to open a pane in it. Workdash cached the analysis for the issue. After sync, `ISSUE-493` appeared in `Workdash → amol-__workdash → analyses` in both clients.

![Joplin terminal showing the ISSUE-493 analysis and its summary of the missing-tab race.](img/joplin-analysis-terminal.png)

![The same ISSUE-493 analysis open in Joplin desktop, with the repository’s analyses notebook selected.](img/joplin-analysis-desktop.png)

## From a Joplin note back to the coding agent

The analysis suggests retrying the pane launch, but opening a pane alone doesn’t prove it landed in the right checkout. In Joplin desktop, open `Workdash → amol-__workdash → notes`, create a regular note, and sync it. The example note adds a check: put a marker file in the issue worktree before triggering the race, then check that the replacement pane can still see the file.

![Joplin desktop showing the Pane retry acceptance check note in the Workdash repository’s notes notebook.](img/joplin-note-desktop.png)

Workdash writes the note as Markdown under `<workdir>/data/<owner>/<repo>/notes/`. Launch an agent with `workdash code 'amol-/workdash#493'` or the Code menu. Workdash supplies that directory in the agent’s launch prompt as `repository notes: ...`. In the coding pane, ask what acceptance check the note adds. The agent can read the note and bring the marker-file check into its plan without you repeating the instructions.

![A Workdash coding pane answering from the synced note: verify that the replacement pane can read the marker file in the original worktree.](img/joplin-note-agent.png)

## Why keep the loop in Workdash?

You can read agent analyses and reviews in the same note-taking app you use to think through the work. The agent gets your follow-up in the issue’s own worktree session, without a separate comment store. Repository notes stay with the project across issues and pull requests, so a useful acceptance check or decision can inform more than one session.

## Safety and limits

Use only a dedicated profile on localhost or a trusted LAN. Anyone who can reach the WebDAV endpoint can access the notebook data; placeholder credentials do not protect it. The integration supports plain Markdown notes, not note history, encryption, attachments, to-dos, trash, or other Joplin sync features. Analyses and reviews are read-only through Joplin, and Workdash restricts note writes to known repositories and safe paths.
