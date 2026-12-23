@feature:F-TUI-STARTUP
Feature: Open the dashboard in Zellij

  @id:F-TUI-STARTUP-S007
  Scenario: Approve Workdash's Zellij permissions on first launch
    Given the user is outside Zellij and has configured a conversational agent
    When the user starts a new Workdash session
    And approves Workdash's first Zellij permission prompt
    Then the permission prompt closes and the dashboard is ready to use

  @id:F-TUI-STARTUP-S008 @private_zellij_server
  Scenario: Move a running agent pane after denying permission
    Given the dashboard is open with a running agent pane in the `dashboard` tab
    When the user requests to move the agent pane to the `project` tab and denies the permission prompt
    Then the pane stays in the `dashboard` tab and Workdash tells the user to restart the dashboard
    When the user presses `q`, leaves that terminal attached to Zellij, and reopens Workdash at the same address from another terminal outside Zellij
    And the user retries the move and approves the permission prompt
    Then the original agent pane appears in the `project` tab without restarting the agent

  @id:F-STARTUP-ZELLIJ-WRAPPER-S002
  Scenario: Open a populated dashboard in the current pane
    Given the user is in a Zellij session with a Workdash address and has a tracked issue titled "Fix the issue"
    When the user runs `workdash`
    Then the dashboard opens in the current pane and shows "Fix the issue"

  @id:F-TUI-STARTUP-S003
  Scenario Outline: Find out how to start a dashboard from a differently named Zellij session
    Given the user is in a Zellij session named "personal" with <address>
    When the user tries to open the dashboard there with `workdash`
    Then Workdash refuses and tells the user to run `workdash` outside Zellij

    Examples:
      | address             |
      | no Workdash address |
      | a Workdash address  |

  @id:F-TUI-STARTUP-S004
  Scenario: Refuse to override the dashboard address from an agent shell
    Given the user is in a Workdash agent shell with address "127.0.0.1:9000"
    When the user runs `workdash --host 127.0.0.1:9001`
    Then Workdash exits with a usage error naming both addresses and explaining that `WORKDASH_HOST` already fixes the session address
    And Workdash tells the user to select the address outside Zellij

  @id:F-TUI-STARTUP-S005
  Scenario: Keep the session address when reopening the dashboard from inside Zellij
    Given the dashboard is running at the selected address
    When the user presses `q` and reruns `workdash` inside the session with a different `WORKDASH_HOST`
    Then Workdash refuses, names both addresses, and leaves the existing panes unchanged

  @id:F-TUI-STARTUP-S006
  Scenario: Refuse to open the dashboard in a session created by an older Zellij
    Given the user is in a Workdash agent shell with address "127.0.0.1:9000" from an older Zellij
    When the user tries to open the dashboard there with `workdash`
    Then Workdash refuses and tells the user to update Zellij and start a new session
