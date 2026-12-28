@feature:F-CLI-EDIT
Feature: Open an editor for a work item from the command line

  Use `workdash edit` to open a configured editor on a work item's worktree
  in a running Workdash session, locally or on a remote dashboard.
  When Branch Diff reuses a fork checkout, it compares the files as they are
  against the last available copy of the parent branch. When upstream tracks
  all branches normally or just the matching parent branch, Branch Diff can
  use the copy fetched by the work item's terminal even if the parent has
  advanced again.

  @id:F-CLI-EDIT-S001
  Scenario: Open a terminal editor in a Zellij pane for an issue
    Given a server-backed Workdash session has loaded dashboard items
    And the current Workdash items include an assigned issue
    And the session has vim configured as an editor that needs a pane
    When the user runs `workdash edit owner/repo#ISSUE-1 --editor vim`
    Then the command reports that vim opened in a pane for `owner/repo#ISSUE-1`

  @id:F-CLI-EDIT-S002
  Scenario: Open a GUI editor without a Zellij session
    Given a server-backed Workdash session is running
    And the Workdash server is not attached to a Zellij session
    And the session has VSCode configured as an editor that does not need a pane
    When the user runs `workdash edit owner/repo#ISSUE-1 --editor code`
    Then the command reports that the code editor opened on the issue's checkout

  @id:F-CLI-EDIT-S003
  Scenario: Refuse a pane editor without a Zellij session
    Given a server-backed Workdash session is running
    And the Workdash server is not attached to a Zellij session
    And the session has vim configured as an editor that needs a pane
    When the user runs `workdash edit owner/repo#ISSUE-1 --editor vim`
    Then the command reports that a Zellij session is required for pane editors

  @id:F-CLI-EDIT-S004
  Scenario: Reject an editor that is not configured
    Given a server-backed Workdash session has loaded dashboard items
    And the current Workdash items include an assigned issue
    When the user runs `workdash edit owner/repo#ISSUE-1 --editor emacs`
    Then the command reports that `emacs` is not a configured editor

  @id:F-CLI-EDIT-S005
  Scenario: Reopen a checked-out fork proposal against its parent release branch
    Given a server-backed Workdash session is running
    And a fork pull request I authored targets the parent repository's release branch
    And I have uncommitted renderer edits and the author has since published a newer renderer
    And the parent release branch has adopted the author's newer renderer
    When the user runs `workdash edit owner/repo#PR-9 --editor branchdiff`
    Then the diff pane shows the previous parent release renderer beside my uncommitted edits
