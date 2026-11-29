@feature:F-TUI-EDIT-MENU
Feature: Edit a work item with a configured editor

  Open an editor on the selected item's worktree from the edit menu,
  without starting a coding agent.

  @id:F-TUI-EDIT-MENU-S001
  Scenario: Open the configured GUI editor on an issue's worktree
    Given an issue is selected for a repository I have not cloned
    And VSCode is configured as an editor that does not need a pane
    When I press "e" and choose "1" from the edit menu
    Then the editor opens directly on the issue's worktree
    And the TUI reports that the editor was launched for that issue
    And no coding agent is launched

  @id:F-TUI-EDIT-MENU-S002
  Scenario: Open a terminal editor in a Zellij pane on a pull request's worktree
    Given a pull request by another author is selected
    And vim is configured as an editor that needs a pane
    When I press "e" and choose the vim entry from the edit menu
    Then the editor opens in a Zellij pane in the pull request's worktree
    And the TUI reports that the editor was launched for that pull request
    And no coding agent is launched

  @id:F-TUI-EDIT-MENU-S003
  Scenario: Compare the selected pull request with its release branch from the edit menu
    Given the selected pull request updates the renderer on a release branch
    When I press "e" and choose the branchdiff entry from the edit menu
    Then the new diff pane shows the release renderer and the proposed renderer side by side

  @id:F-TUI-EDIT-MENU-S004
  Scenario: Back out of the edit menu without editing
    Given an issue is selected for a repository I have not cloned
    When I press "e" and then Esc in the edit menu
    Then I return to the dashboard without starting an editor or preparing a checkout
