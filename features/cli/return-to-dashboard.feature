@feature:F-CLI-RETURN-TO-DASHBOARD
Feature: Return to a running dashboard

  @id:F-STARTUP-ZELLIJ-WRAPPER-S010
  @id:F-STARTUP-ZELLIJ-WRAPPER-S019
  @id:F-STARTUP-ZELLIJ-WRAPPER-S025
  Scenario: Return to the running dashboard from another tab
    Given the dashboard is running in the session named after its address and the active tab is a work tab
    And the user has moved the configuration file aside
    When the user runs `workdash --refresh` from another terminal
    Then Workdash reports that the new options are ignored
    When the user selects the `dashboard` tab and presses `/` in the returning terminal
    Then the filter opens in the original dashboard without starting a second dashboard
    And Workdash does not prompt for setup or recreate the configuration file
