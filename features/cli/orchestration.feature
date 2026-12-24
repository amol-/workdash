@feature:F-CLI-ORCHESTRATION
Feature: CLI orchestration commands

  Use the command line to check work, start or find an agent, and manage panes
  and todos in a running Workdash session, locally or on a remote dashboard.
  Existing Todo worktrees remain usable when their origin switches between HTTPS and SSH
  for the same repository or drops an HTTPS username in favor of a credential helper.
  On GitHub.com, GitLab.com, and Codeberg.org, adding or removing a `.git` suffix
  also preserves the checkout.

  @id:F-CLI-ORCHESTRATION-S003
  Scenario: Find the agent and terminal for an issue
    Given a server-backed Workdash session is running
    And that session has an agent and a terminal for `owner/repo#ISSUE-1`
    When the user runs `workdash info`
    Then the system reports the Workdash session name
    And the listing identifies `terminal_1` as the agent and `terminal_2` as the terminal for `owner/repo#ISSUE-1`

  @id:F-CLI-ORCHESTRATION-S004
  Scenario: Start Workdash when info cannot reach it
    Given no server-backed Workdash session is running
    When the user runs `workdash info`
    Then the command tells the user to start it with `workdash`
    When the user starts `workdash` and retries `workdash info`
    Then the system reports the Workdash session name

  @id:F-CLI-ORCHESTRATION-S009
  Scenario: Get an analysis report for an assigned issue
    Given a server-backed Workdash session has loaded dashboard items
    And the current Workdash items include an assigned issue without cached analysis
    When the user runs `workdash analyze owner/repo#ISSUE-1 --agent codex`
    Then the command shows the Markdown report link for `owner/repo#ISSUE-1` from `codex`

  @id:F-CLI-ORCHESTRATION-S012
  Scenario: Find an ordinary shell alongside work panes
    Given a server-backed Workdash session is running
    And that session has an agent and a terminal for `owner/repo#ISSUE-1`
    And the user has an ordinary shell in the `scratch` tab
    When the user runs `workdash info`
    Then the listing does not show `terminal_11`
    When the user runs `workdash info --all`
    Then the listing identifies the shell in `scratch` as `terminal_11`

  @id:F-CLI-ORCHESTRATION-S027
  Scenario: Open a shell to inspect an issue's checkout
    Given a server-backed Workdash session has loaded dashboard items
    And the current Workdash items include an assigned issue
    When the user runs `workdash terminal owner/repo#ISSUE-1`
    Then the command identifies the new shell's pane and checkout for `owner/repo#ISSUE-1`

  @id:F-CLI-ORCHESTRATION-S051
  Scenario: Open a GitHub.com project chat when the dashboard defaults to GitHub Enterprise
    Given a server-backed Workdash session is ready to answer
    And the dashboard defaults to a GitHub Enterprise host
    When the user runs `workdash chat owner/repo`
    Then the command identifies the new chat pane and shared checkout for `owner/repo`
    And the checkout is for `https://github.com/owner/repo`
    When the user runs `workdash chat OWNER/Repo`
    Then the command reuses the same checkout

  @id:F-CLI-ORCHESTRATION-S061
  Scenario: Open a project chat with the dashboard's private Git credentials
    Given a server-backed Workdash session is ready to answer
    And the dashboard's Git config supplies an askpass script for `https://git.example/owner/private.git`
    When the user runs `workdash chat https://git.example/owner/private.git`
    Then the chat opens with the private project's files without asking the user to sign in

  @id:F-CLI-ORCHESTRATION-S062
  Scenario: Plan a GitHub change in a project chat over SSH port 443
    Given a server-backed Workdash session is ready to answer
    And `ssh://git@ssh.github.com:443/OWNER/REPO.git` is available
    When the user runs `workdash chat ssh://git@ssh.github.com:443/OWNER/REPO.git`
    Then the chat briefing explains how to hand off a change to a coding agent that opens a pull request
    When the user runs `workdash chat https://github.com/OWNER/REPO.git`
    Then the HTTPS chat reuses the SSH checkout without changing its remote

  @id:F-CLI-ORCHESTRATION-S056
  Scenario: Code a pull request from a fork's default branch without disturbing its local clone
    Given a server-backed Workdash session is ready to answer
    And authored pull request `owner/repo#50` uses the `main` branch already open in the fork's local clone
    When the user runs `workdash code https://github.com/owner/repo/pull/50`
    Then coding opens on the fork's `main` in a separate checkout and leaves the local clone unchanged

  @id:F-CLI-ORCHESTRATION-S052
  Scenario: Inspect the dashboard while opening a project chat
    Given a server-backed Workdash session is ready to answer
    When the user runs `workdash info` while `workdash chat owner/repo` is downloading the project
    Then the listing reports the Workdash session before the download finishes
    And the chat command identifies the new pane once the project is ready

  @id:F-CLI-ORCHESTRATION-S057
  Scenario: Retry a project chat after another dashboard finishes preparing it
    Given a server-backed Workdash session is ready to answer
    And the user has opened a chat about `owner/docs`
    When another dashboard starts downloading `owner/repo`
    And the user runs `workdash chat owner/repo`
    Then the command says the project is busy and asks the user to retry
    When the user runs `workdash chat owner/docs`
    Then the chat reopens in the same shared checkout without downloading it again
    When the other dashboard finishes downloading the project
    And the user runs `workdash chat owner/repo`
    Then the chat command identifies the new pane once the project is ready

  @id:F-CLI-ORCHESTRATION-S053
  Scenario: Start GitHub work after chatting about a mirror
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #1
    And the mirror and its GitHub counterpart are available
    And todo #110 targets the mirror
    When the user opens a chat about `https://codeberg.org/owner/repo.git`
    And the user runs `workdash code owner/repo#ISSUE-1 --agent pi`
    Then the command reports that pi launched in a pane for `owner/repo#ISSUE-1`
    And the issue opens in its GitHub worktree
    When the user runs `workdash code owner/repo#ISSUE-WT110 --agent pi`
    Then the todo opens a worktree from the mirror checkout
    When the user opens a chat about `https://codeberg.org/owner/repo.git`
    Then the chat reopens in the same mirror checkout

  @id:F-CLI-ORCHESTRATION-S055
  Scenario: Start GitHub work after coding a mirror Todo
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #1
    And the mirror and its GitHub counterpart are available
    And todo #110 targets the mirror
    When the user runs `workdash code owner/repo#ISSUE-WT110 --agent pi`
    Then the command reports that pi launched in a pane for `owner/repo#ISSUE-WT110`
    When the user runs `workdash code owner/repo#ISSUE-1 --agent pi`
    Then the issue opens in its GitHub worktree

  @id:F-CLI-ORCHESTRATION-S059
  Scenario: Code a mirror Todo without disturbing local notes
    Given a server-backed Workdash session is ready to answer
    And the mirror and its GitHub counterpart are available
    And todo #110 targets the mirror
    And local notes occupy the mirror's usual checkout path
    And Git is configured to access the mirror only for checkouts under `.workdash-chat/`
    When the user runs `workdash code owner/repo#ISSUE-WT110 --agent pi`
    Then the coding agent opens in a worktree for the mirror and the notes are unchanged

  @id:F-CLI-ORCHESTRATION-S058
  Scenario: Resume a mirror Todo after switching its origin to SSH
    Given a server-backed Workdash session is ready to answer
    And `https://git.example/group/owner/repo.git` and its GitHub counterpart are available
    And todo #110 targets the mirror
    When the user runs `workdash code owner/repo#ISSUE-WT110 --agent pi`
    Then the command reports that pi launched in a pane for `owner/repo#ISSUE-WT110`
    When the user saves a draft, closes the coding pane, and switches the Todo checkout's origin to SSH
    And the user runs `workdash code owner/repo#ISSUE-WT110 --agent pi`
    Then the coding agent opens in the original Todo checkout with the draft intact

  @id:F-CLI-ORCHESTRATION-S060
  Scenario: Resume a mirror Todo after moving HTTPS login to a credential helper
    Given a server-backed Workdash session is ready to answer
    And `https://oauth2@gitlab.example/owner/repo.git` and its GitHub counterpart are available
    And todo #110 targets the mirror
    When the user runs `workdash code owner/repo#ISSUE-WT110 --agent pi`
    Then the command reports that pi launched in a pane for `owner/repo#ISSUE-WT110`
    When the user saves a draft, closes the coding pane, and switches the Todo checkout's origin to `https://gitlab.example/owner/repo.git`
    And the user runs `workdash code owner/repo#ISSUE-WT110 --agent pi`
    Then the coding agent opens in the original Todo checkout with the draft intact

  @id:F-CLI-ORCHESTRATION-S054
  Scenario: Open a project chat from an existing checkout while its host is offline
    Given a server-backed Workdash session is ready to answer
    And `https://codeberg.org/owner/repo.git` is already checked out locally but its host is offline
    When the user opens a chat about `https://codeberg.org/owner/repo.git`
    Then the chat opens in the existing local checkout

  @id:F-CLI-ORCHESTRATION-S019
  Scenario: Check the output of a work terminal
    Given a server-backed Workdash session is running
    And a work terminal `terminal_23` displays "Local checks finished."
    When the user runs `workdash info`
    Then the listing shows `terminal_23`
    When the user runs `workdash read terminal_23`
    Then the command displays "Local checks finished."

  @id:F-CLI-ORCHESTRATION-S023
  Scenario: Close an unneeded work terminal
    Given a server-backed Workdash session is running
    And work terminals `terminal_26` and `terminal_27` are open
    When the user runs `workdash info`
    Then the listing shows `terminal_26`
    When the user runs `workdash close terminal_26`
    Then the command confirms that it accepted the close
    When the user runs `workdash info`
    Then the listing does not show `terminal_26`
    And the listing shows `terminal_27`

  @id:F-CLI-ORCHESTRATION-S030
  Scenario: Capture a follow-up for a repository
    Given a server-backed Workdash session is running
    When the user runs `workdash todo "Fix the flaky test" --target owner/repo`
    Then the system reports the created Workdash item ID and issue URL

  @id:F-CLI-ORCHESTRATION-S034
  Scenario: File a todo from a client of a remote dashboard
    Given the user's dashboard is running on `dashboard.lan` instead of locally
    When the user runs `workdash todo "Fix the flaky test" --target owner/repo --host dashboard.lan`
    Then the new todo appears under `owner/repo` in `workdash list --host dashboard.lan`

  @id:F-CLI-ORCHESTRATION-S035
  Scenario: Keep detailed notes separate from a todo's title
    Given a server-backed Workdash session is running
    When the user runs `workdash todo "Fix the flaky test" --target owner/repo --body` with these notes:
      """
      The test fails when run after the export tests.

      Compare the saved settings before and after export and document the result.
      """
    Then the created issue is titled "Fix the flaky test" and includes those notes
    And the system reports the created Workdash item ID and issue URL

  @id:F-CLI-ORCHESTRATION-S037
  Scenario: Start coding an unlisted issue on a remote dashboard
    Given a server-backed Workdash session has loaded dashboard items
    And the current Workdash items do not include `owner/repo#ISSUE-99`
    And GitHub has the accessible issue `owner/repo#ISSUE-99`
    When the user runs `workdash code owner/repo#99 --agent pi --host dashboard.lan`
    Then the command shows the new pane for `owner/repo#ISSUE-99` running `pi`

  @id:F-CLI-ORCHESTRATION-S038
  Scenario: Find the agent already working on an issue
    Given a server-backed Workdash session has loaded dashboard items
    And the current dashboard items include `owner/repo#ISSUE-1`
    And the worktree of `owner/repo#ISSUE-1` already exists
    And an agent pane is running in that worktree
    When the user runs `workdash code owner/repo#ISSUE-1 --agent pi`
    Then the command shows that pane `terminal_7` is already running for `owner/repo#ISSUE-1`
    And no coding agent is launched

  @id:F-CLI-ORCHESTRATION-S063
  Scenario: Start coding with Git settings scoped to the project's usual checkout
    Given a server-backed Workdash session is ready to answer
    And the first checkout for `Acme/Project#ISSUE-42` needs Git settings scoped to `Acme_Project/`
    When the user runs `workdash code Acme/Project#ISSUE-42 --agent pi`
    Then the coding agent opens in an issue worktree backed by the `Acme_Project` checkout

  @id:F-CLI-ORCHESTRATION-S040
  Scenario: Code launches a plan-first coding session by default
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #1
    When the user runs `workdash code owner/repo#ISSUE-1 --agent pi`
    Then the command reports that pi launched in a pane for `owner/repo#ISSUE-1`
    And the agent is asked to propose a plan rather than start implementation

  @id:F-CODING-LAUNCH-S031
  Scenario: Continue an issue's open pull request from the command line
    Given a server-backed Workdash session is ready to answer
    And GitHub issue `owner/repo#42` is open and closed by open pull request `owner/repo#51` whose CI failed
    And pull request #51 has an existing worktree on branch `pr-branch`
    When the user runs `workdash code owner/repo#42 --agent pi --autostart`
    Then the command reports that pi launched in a pane for `owner/repo#ISSUE-42`
    And the command shows the existing pull request checkout as the pane's working directory

  @id:F-CLI-ORCHESTRATION-S048
  Scenario: Autostart starts nothing for a pull request that is already done
    Given a server-backed Workdash session is ready to answer
    And authored pull request `owner/repo#51` is already merged
    And authored pull request `owner/repo#52` was closed without merging
    And authored pull request `owner/repo#53` is approved and waiting for a human to merge it
    And authored pull request `owner/repo#54` is waiting for review
    When the user runs `workdash code owner/repo#PR-51 --agent pi --autostart`
    Then the command fails saying that pull request is already merged
    And no coding agent is launched and no worktree is prepared
    When the user runs `workdash code owner/repo#PR-52 --agent pi --autostart`
    Then the command fails saying that pull request was closed without merging
    When the user runs `workdash code owner/repo#PR-53 --agent pi --autostart`
    Then the command fails saying that pull request is approved and waiting for a human to merge it
    When the user runs `workdash code owner/repo#PR-54 --agent pi --autostart`
    Then the command fails saying that pull request is waiting for review

  @id:F-CLI-ORCHESTRATION-S047
  Scenario: Coding a pull request follows its newly linked issue
    Given a server-backed Workdash session has loaded dashboard items
    And authored pull request `owner/repo#50` has a branch but no linked issue
    When the user runs `workdash code https://github.com/owner/repo/pull/50`
    Then code opens in the checkout for `owner_repo_50`
    When the author links pull request `owner/repo#50` to issue `owner/repo#1`
    And the user runs `workdash code https://github.com/owner/repo/pull/50`
    Then code opens in the checkout for `owner_repo_1`
    And the original pull request checkout is left untouched

  @id:F-CLI-ORCHESTRATION-S041
  Scenario: Code with autostart launches an autonomous coding session
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #1
    When the user runs `workdash code owner/repo#ISSUE-1 --agent pi --autostart`
    Then the command reports that pi launched in a pane for `owner/repo#ISSUE-1`
    And the agent is asked to start implementing without routine confirmation

  @id:F-CLI-ORCHESTRATION-S043
  Scenario: Start a coding agent in a named tab on a remote dashboard
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #1
    When the user runs `workdash code owner/repo#ISSUE-1 --group epic --host dashboard.lan`
    Then the command reports a new agent in tab `epic`

  @id:F-CLI-ORCHESTRATION-S048
  Scenario: Start a coding agent in the project's own tab by default
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #1
    When the user runs `workdash code owner/repo#ISSUE-1 --agent pi`
    Then the command reports that pi launched in a pane for `owner/repo#ISSUE-1` in tab `repo`

  @id:F-CLI-ORCHESTRATION-S049
  Scenario: Open a shell in the project's own tab by default
    Given a server-backed Workdash session has loaded dashboard items
    And the current Workdash items include an assigned issue
    When the user runs `workdash terminal owner/repo#ISSUE-1`
    Then the command identifies the new shell's pane and checkout for `owner/repo#ISSUE-1`
    And the terminal opens in tab `repo`

  @id:F-CLI-ORCHESTRATION-S050
  Scenario: Open a shell in a named tab
    Given a server-backed Workdash session has loaded dashboard items
    And the current Workdash items include an assigned issue
    When the user runs `workdash terminal owner/repo#ISSUE-1 --group epic`
    Then the command identifies the new shell's pane and checkout for `owner/repo#ISSUE-1`
    And the terminal opens in tab `epic`

  @id:F-CLI-ORCHESTRATION-S046
  Scenario: Start a pull request review
    Given an open pull request is available for review
    When the user runs `workdash review owner/repo#PR-2`
    Then the command reports that the review started and where to find its document

  @id:F-CLI-ORCHESTRATION-S044 @id:F-CODING-AUTOCLOSE-S010
  Scenario: Close an idle coding pane when its work is ready to merge
    Given a server-backed Workdash session is ready to answer
    And issue `owner/repo#42` has an open pull request `owner/repo#51` whose checks are still running
    When the user runs `workdash code owner/repo#ISSUE-42 --agent pi --autoclose`
    Then Workdash reports the new agent pane with autoclose enabled
    When pull request `owner/repo#51` becomes ready to merge with all changes published
    And the agent goes idle
    Then the supervised pane is closed

  @id:F-CODING-AUTOCLOSE-S022
  Scenario: Resolve unpublished work before closing a finished coding pane
    Given a server-backed Workdash session is ready to answer
    And issue `owner/repo#42` has an open pull request `owner/repo#51` whose checks are still running
    When the user runs `workdash code owner/repo#ISSUE-42 --agent pi --autoclose`
    And pull request `owner/repo#51` becomes ready to merge with unpublished work in the checkout
    And the agent goes idle
    Then the agent is asked to resolve the unpublished work safely
    When the agent publishes or safely resolves the work and goes idle
    Then the supervised pane is closed

  @id:F-CODING-AUTOCLOSE-S005
  Scenario: Close an active coding pane when its pull request merges
    Given a server-backed Workdash session is ready to answer
    And issue `owner/repo#42` has an open pull request `owner/repo#51` whose checks are still running
    When the user runs `workdash code owner/repo#ISSUE-42 --agent pi --autoclose`
    And pull request `owner/repo#51` merges while the agent is still producing output
    Then the supervised pane is closed

  @id:F-CODING-AUTOCLOSE-S021
  Scenario: Close an idle pane whose issue gained an open sub-issue instead of nudging it
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #42
    When the user runs `workdash code owner/repo#ISSUE-42 --agent pi --autoclose`
    And issue `owner/repo#42` gains an open sub-issue `owner/repo#43`
    And the agent goes idle
    Then the supervised pane is closed
    And the agent receives no message

  @id:F-CODING-AUTOCLOSE-S006 @id:F-CODING-AUTOCLOSE-S008
  Scenario: Keep an idle agent working as failing checks and review feedback arrive
    Given a server-backed Workdash session is ready to answer
    And issue `owner/repo#42` has an open pull request `owner/repo#51` whose checks are still running
    When the user runs `workdash code owner/repo#ISSUE-42 --agent pi --autoclose`
    And pull request `owner/repo#51` develops a failing check `tests`
    And the agent goes idle
    Then the agent receives a message to fix the failing checks
    When a reviewer requests changes on pull request `owner/repo#51`
    And the agent goes idle
    Then the agent receives a message to address the review feedback

  @id:F-CODING-AUTOCLOSE-S024
  Scenario: New pull request work reaches an agent blocked by unpublished work
    Given a server-backed Workdash session is ready to answer
    And issue `owner/repo#42` has an open pull request `owner/repo#51` whose checks are still running
    When the user runs `workdash code owner/repo#ISSUE-42 --agent pi --autoclose`
    And pull request `owner/repo#51` becomes ready to merge with unpublished work in the checkout
    And the agent remains idle despite reminders
    Then the dashboard reports the pane is blocked by unpublished work
    When pull request `owner/repo#51` develops a failing check `tests`
    And the agent goes idle
    Then the agent receives a message to fix the failing checks

  @id:F-CODING-AUTOCLOSE-S023
  Scenario: Resolve a blocked coding checkout from another terminal
    Given a server-backed Workdash session is ready to answer
    And issue `owner/repo#42` has an open pull request `owner/repo#51` whose checks are still running
    When the user runs `workdash code owner/repo#ISSUE-42 --agent pi --autoclose`
    And pull request `owner/repo#51` becomes ready to merge with unpublished work in the checkout
    And the agent remains idle despite reminders
    Then the dashboard reports the pane is blocked by unpublished work
    When the user resolves the unpublished work in another terminal
    Then the supervised pane is closed
    And the dashboard no longer reports the blocked pane
    And the agent receives no further reminders
