@feature:F-ANALYSIS-DIALOG
Feature: Cancel an analysis choice

  @id:F-ANALYSIS-DIALOG-S003
  Scenario: Return to triage without analyzing the item
    Given a work item is selected
    When the user presses "a" and then Esc in the analysis menu
    Then the user is back at the work table without opening an analysis

  @id:F-ANALYSIS-DIALOG-S004
  Scenario: Go back from the agent list without analyzing
    Given a work item is selected
    When the user opens the analysis menu with "a", chooses "a" to perform an analysis, and presses Esc twice
    Then the menu returns to the analysis actions after the first Esc
    And the user is back at the work table without opening an analysis
