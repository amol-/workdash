@feature:F-CLI-CHAT
Feature: Discuss a project from the command line

  Use `workdash chat` to explore a repository without starting work on an issue.

  @id:F-CLI-CHAT-S001
  Scenario: Open and return to a project conversation
    Given a server-backed Workdash session is running
    When the user runs `workdash chat owner/repo`
    Then the command reports a new read-only chat pane for `owner/repo`
    When the user runs `workdash chat owner/repo` again
    Then the command reports that the same chat pane is already running
