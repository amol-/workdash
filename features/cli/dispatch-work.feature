@feature:F-DISPATCH
Feature: Dispatch one ready issue

  Use `workdash dispatch` to launch one ready issue and return to the command
  line while the server supervises the agent.

  @id:F-DISPATCH-S001
  Scenario: Preview the next issue and resume its pull request
    Given a server-backed Workdash session is ready to answer
    And `owner/repo` has an older unstarted issue #1 and issue #42 with authored pull request #51 whose CI failed
    And pull request #51 has an existing worktree
    When the user runs `workdash ready owner/repo`
    Then the preview lists `owner/repo#ISSUE-42` first as work to fix CI
    When the user runs `workdash dispatch owner/repo --agent pi`
    Then dispatch reports launching `owner/repo#ISSUE-42` to `fix_ci`
    And dispatch reports the existing pull request worktree as the agent's working directory
    And dispatch reports that autoclose is enabled

  @id:F-DISPATCH-S002
  Scenario: Start work on a specific unstarted issue
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #42 with no sub-issues or pull request
    When the user runs `workdash dispatch owner/repo#42`
    Then dispatch reports launching `owner/repo#ISSUE-42` to `implement`

  @id:F-DISPATCH-S003
  Scenario: Dispatch remaining work from a closed parent
    Given a server-backed Workdash session is ready to answer
    And closed issue `owner/parent#42` has open nested descendant `owner/child#7` with no open descendants
    And an unrelated issue in `owner/parent` is also ready
    When the user runs `workdash dispatch owner/parent#42`
    Then dispatch reports launching `owner/child#ISSUE-7` to `implement`
    And dispatch reports the agent in tab `child`

  @id:F-DISPATCH-S004
  Scenario: Start the final verification after the parent's subtasks are done
    Given a server-backed Workdash session is ready to answer
    And open issue `owner/repo#42` has only closed sub-issues
    When the user runs `workdash dispatch owner/repo#42`
    Then dispatch reports launching `owner/repo#ISSUE-42` to `implement`

  @id:F-DISPATCH-S010
  Scenario: Dispatch ready work on a remote dashboard in a chosen tab
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #42
    When the user runs `workdash dispatch owner/repo --host dashboard.lan --agent pi --group epic`
    Then dispatch reports launching `owner/repo#ISSUE-42` to `implement`
    And dispatch reports agent `pi` in tab `epic`
    And dispatch reports that autoclose is enabled

  @id:F-DISPATCH-S011
  Scenario: Dispatch does not brief the agent to decompose the issue
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #42 with no sub-issues or pull request
    When the user runs `workdash dispatch owner/repo#42`
    Then dispatch reports launching `owner/repo#ISSUE-42` to `implement`
    And the launched agent's briefing contains no decompose instructions

  @id:F-DISPATCH-S012
  Scenario: Code does not brief the agent to decompose the issue
    Given a server-backed Workdash session is ready to answer
    And GitHub repository `owner/repo` has open issue #42 with no sub-issues or pull request
    When the user runs `workdash code owner/repo#42 --agent pi`
    Then the command reports that pi launched in a pane for `owner/repo#ISSUE-42`
    And the launched agent's briefing contains no decompose instructions

  @id:F-DISPATCH-S011
  Scenario: Inspect a blocked supervised coding pane
    Given a coding agent launched with autoclose is idle without a linked pull request
    When the user inspects the supervised pane with `workdash info`
    Then the pane explains the link was missing when blocked, advises against changing an existing pull request's base, and tells the user how to resume

  @id:F-DISPATCH-S013
  Scenario: Dispatch the actionable blocker of a blocked issue
    Given a server-backed Workdash session is ready to answer
    And GitHub issue `owner/repo#1` is open and blocked by `owner/repo#2`
    When the user runs `workdash dispatch owner/repo#1`
    Then dispatch reports launching `owner/repo#ISSUE-2` to `implement`

  @id:F-DISPATCH-S014
  Scenario: Report the blocker when dispatch finds only work a human can do
    Given a server-backed Workdash session is ready to answer
    And GitHub issue `owner/repo#1` is open and blocked by `owner/repo#2`
    And GitHub issue `owner/repo#2` is open and closed by open pull request `owner/repo#5` of another author
    When the user runs `workdash dispatch owner/repo#1`
    Then the system prints a line `No ready work found.`
    And the system prints a line `owner/repo#1 is blocked by owner/repo#2`
