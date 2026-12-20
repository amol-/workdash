@feature:F-TUI-STARTUP
Feature: Open the dashboard in Zellij

  @id:F-STARTUP-ZELLIJ-WRAPPER-S002
  Scenario: Open a populated dashboard in the current pane
    Given the user is in a Zellij session with a Workdash address and has a tracked issue titled "Fix the issue"
    When the user runs `workdash`
    Then the dashboard opens in the current pane and shows "Fix the issue"

  @id:F-TUI-STARTUP-S003
  Scenario: Find out how to start a dashboard from a hand-created Zellij session
    Given the user is in a Zellij session without a Workdash address
    When the user tries to open the dashboard there with `workdash`
    Then Workdash refuses and tells the user to run `workdash` outside Zellij

  @id:F-TUI-STARTUP-S004
  Scenario: Refuse to override the dashboard address from an agent shell
    Given the user is in a Workdash agent shell with address "127.0.0.1:9000"
    When the user runs `workdash --host 127.0.0.1:9001` in that shell
    Then Workdash refuses, names both addresses, and explains that the session address is already fixed
    And Workdash tells the user to select an address by running `workdash` outside Zellij

  @id:F-TUI-STARTUP-S005
  Scenario: Keep the session address when reopening the dashboard from inside Zellij
    Given the dashboard is running at the selected address
    When the user presses `q` and reruns `workdash` inside the session with a different `WORKDASH_HOST`
    Then Workdash refuses, names both addresses, and leaves the existing panes unchanged
