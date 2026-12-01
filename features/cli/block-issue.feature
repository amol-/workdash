@feature:F-CLI-BLOCK
Feature: Sequence independently executable issues

  `workdash block ISSUE --by BLOCKER` records a native GitHub prerequisite
  through a running Workdash server. It does not change issue hierarchy.

  @id:F-CLI-BLOCK-S001
  Scenario: Sequence two siblings without changing their hierarchy
    Given issues `owner/repo#44` and `owner/repo#43` are independently ready siblings
    When the user runs `workdash block owner/repo#44 --by owner/repo#43`
    Then the command reports that `owner/repo#44` is blocked by `owner/repo#43`
    And only `owner/repo#43` remains ready and is selected by dispatch
    When `owner/repo#43` closes on GitHub
    Then `owner/repo#44` is ready again

  @id:F-CLI-BLOCK-S002
  Scenario: Record a cross-repository prerequisite from another machine
    Given the dashboard at `dashboard.lan` does not list the issues to link
    When the user runs `workdash block owner/repo#ISSUE-44 --by https://github.com/other/lib/issues/43 --host dashboard.lan`
    Then the command reports that `owner/repo#44` is blocked by `other/lib#43`
    When the user repeats the command
    Then the command reports that the prerequisite already exists

  @id:F-CLI-BLOCK-S003
  Scenario: Start the dashboard before recording a prerequisite
    Given no Workdash server is running
    When the user runs `workdash block owner/repo#44 --by owner/repo#43`
    Then the command reports that `workdash` must be running
