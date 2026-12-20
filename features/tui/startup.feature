@feature:F-TUI-STARTUP
Feature: Open the dashboard in Zellij

  @id:F-STARTUP-ZELLIJ-WRAPPER-S002
  Scenario: Open a populated dashboard in the dashboard tab
    Given the system is running inside a Zellij session
    And the user has a tracked issue titled "Fix the issue"
    When the user runs `workdash`
    Then the dashboard opens in the `dashboard` tab and shows "Fix the issue"

  @id:F-STARTUP-ZELLIJ-WRAPPER-S033
  Scenario: Open the dashboard at the address shared by the current Zellij session
    Given the current Zellij session inherits a custom `WORKDASH_HOST`
    When the user runs `workdash` in that session
    Then the user can run `workdash info` from their shell without passing an address

  @id:F-STARTUP-ZELLIJ-WRAPPER-S034
  Scenario: Choose a custom start address in an existing Zellij session
    Given the user is in a Zellij session with no `WORKDASH_HOST` set
    When the user runs `workdash --host` with a custom address in that session
    Then the dashboard opens in the `dashboard` tab and shows "Fix the issue"
    And the user can run `workdash info --host` at the custom address
