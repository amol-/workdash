@feature:F-TUI-WORKTREES
Feature: Start and resume work on the dashboard

  Open a coding agent or terminal from the code menu without managing checkouts by hand.

  @id:F-CODING-LAUNCH-S001
  Scenario: Start coding an issue without cloning the repository first
    Given an issue is selected for a repository I have not cloned
    When I press "c", choose "1" from the code menu, and decline autostart
    Then the chosen coding agent opens with the repository's current default-branch code
    And the agent is preloaded with the issue's GitHub context
    And the TUI reports that the session was launched for that issue
    And the agent is asked to propose a plan rather than start implementation

  @id:F-CODING-LAUNCH-S047
  Scenario: Start new issue work on a repository with a nonstandard default branch
    Given an issue in a repository whose default branch is development
    When I start a coding agent for the issue
    Then the agent opens with the current default-branch code
    And the agent is told to use development as the base for a new pull request

  @id:F-CODING-LAUNCH-S006
  Scenario: Continue an authored pull request with a coding agent
    Given my own pull request is selected on the dashboard
    When I press "c", choose "1" from the code menu, and decline autostart
    Then the coding agent opens on my pull request's branch to plan how to build on my changes
    And the agent is told to preserve the pull request's base

  @id:F-CODING-LAUNCH-S007
  Scenario: Open an interactive review of another author's pull request
    Given a pull request by another author is selected
    When I press "c", choose "1" from the code menu, and decline autostart
    Then the coding agent opens on the pull request's branch to discuss review findings, not to implement changes

  @id:F-CODING-LAUNCH-S019
  Scenario: Return to a running coding agent from the dashboard
    Given my selected issue has a running coding agent
    When I press "c" to return to the running agent
    Then I return to the running agent's pane without starting a new agent

  @id:F-CODING-LAUNCH-S003
  Scenario: Back out of the code menu without starting work
    Given an issue is selected for a repository I have not cloned
    When I press "c" and then Esc in the code menu
    Then I return to the dashboard without starting an agent or preparing a checkout

  @id:F-WORKTREES-CONCURRENT-S001
  Scenario: Open another issue while a checkout is being prepared
    Given issues #42 and #43 from the same repository are on the dashboard
    When `workdash terminal owner/repo#42` is waiting for its checkout and I use the code menu to open terminals for #43 and then #42
    Then the terminal for #43 opens before the command for #42 finishes
    And the dashboard terminal and the command for #42 both open in the same ready checkout

  @id:F-WORKTREES-PR-S001
  Scenario: Inspect a pull request's changes in a terminal
    Given a pull request by another author is selected
    When I press "c" and choose "t" from the code menu
    Then the terminal opens on the pull request's branch with its proposed changes

  @id:F-WORKTREES-PR-S005
  Scenario: Inspect another pull request while a fork checkout is being prepared
    Given pull requests #42 and #43 target a base branch in their own fork
    When `workdash terminal https://github.com/contributor/repo/pull/42` is waiting for its checkout and I press "c" then "t" on #43
    Then the terminal for #43 opens before the command for #42 finishes

  @id:F-WORKTREES-PR-S004
  Scenario: Continue issue work from the pull request that closes it
    Given I started work from an issue and left local changes in its checkout
    And my same-repository pull request from that branch now replaces the issue on the dashboard
    And GitHub is temporarily unavailable
    When I press "c" and choose "t" from the code menu
    Then the terminal opens in the same checkout with my local changes

  @id:F-WORKTREES-REUSE-S001
  Scenario: Pick up where I left off with the latest remote changes
    Given I closed the terminal for an issue after making local edits
    And a new commit is available on its branch that does not conflict with my edits
    When I press "c" and choose "t" from the code menu
    Then the terminal opens in the same checkout with my local changes
    And the latest remote changes are visible in the checkout

  @id:F-WORKTREES-REUSE-S002
  Scenario: Pick up changes from the issue branch's configured upstream
    Given I closed the terminal for an issue whose branch follows another local branch
    And the upstream branch has a new commit
    When I press "c" and choose "t" from the code menu
    Then the terminal opens in the same checkout with the upstream changes

  @id:F-CODING-LAUNCH-S046
  Scenario: Plan how to continue linked pull request work from the issue checkout
    Given I closed the terminal for an issue after making local edits
    And my authored pull request closes the issue and has review feedback
    When I press "c", choose "1" from the code menu, and decline autostart
    Then the agent opens in my existing issue checkout
    And the agent is asked to plan how to build on the pull request and address its review feedback

  @id:F-CODING-LAUNCH-S048
  Scenario: Start issue work when default branch metadata is unavailable
    Given an issue in a repository whose default branch metadata is unavailable
    When I start a coding agent for the issue
    Then the agent is told to use GitHub's default branch as the base for a new pull request

  @id:F-CODING-LAUNCH-S049
  Scenario: Start an autonomous coding session after accepting autostart
    Given an issue is selected for a repository I have not cloned
    When I press "c", choose "1" from the code menu, and accept autostart
    Then the chosen coding agent opens with the repository's current default-branch code
    And the TUI reports that the session was launched for that issue
    And the agent is briefed to work autonomously and publish a pull request

  @id:F-CODING-LAUNCH-S050
  Scenario: Back out of the autostart prompt without starting work
    Given an issue is selected for a repository I have not cloned
    When I press "c", choose "1" from the code menu, and back out of the autostart prompt
    Then I return to the dashboard without starting an agent
