@feature:F-TUI-TODO-CLOSE
Feature: Close a todo
  Close a captured issue when there is no more work to do on it, from the
  dashboard or the CLI.

  @id:F-TODO-CLOSE-S002
  Scenario: Close a todo from the dashboard with the done key
    Given the dashboard lists todo `owner/todos#ISSUE-42`
    When the user presses "d" on the todo row
    Then the command hint offered "(d)one" instead of "(d)ispatch" on the todo row
    And no autodispatch agent chooser opens or session starts
    And the status footer confirms the todo was closed
    And the closed todo is removed from the dashboard

  @id:F-TODO-CLOSE-S003
  Scenario: The command hint follows the selected row
    Given the dashboard lists a todo and an issue in another repository
    When the user moves the selection over every row
    Then the hint shows "(d)one" on the todo row and "(d)ispatch" on every other row
