@feature:F-TUI-STARTUP
Feature: Open the dashboard in Zellij

  First launch works even when the Workdash installation path contains `#`.
  If the Zellij session is saved before the first permission prompt is answered,
  the restored dashboard shows a working permission prompt.
  If a Workdash action times out while waiting for permission, the user can
  approve the same prompt and retry without restarting the dashboard.
  Approving permissions for one Workdash installation does not approve another.

  @id:F-TUI-STARTUP-S007
  Scenario: Approve Workdash's Zellij permissions on first launch
    Given the user is outside Zellij and has configured a conversational agent
    When the user starts a new Workdash session
    And approves Workdash's first Zellij permission prompt
    Then the permission prompt closes and the dashboard is ready to use

  @private_zellij_server @id:F-TUI-STARTUP-S008
  Scenario: Get another Zellij permission prompt after declining the first
    Given the user is outside Zellij and has configured a conversational agent
    When the user starts a new Workdash session
    And declines Workdash's first Zellij permission prompt
    And the user presses `q` in the dashboard and runs `workdash` from another terminal
    And selects the reopened dashboard tab and presses Space there
    Then the Workdash permission prompt is available again in that tab

  @id:F-STARTUP-ZELLIJ-WRAPPER-S002
  Scenario: Open a populated dashboard
    Given the user is in a Zellij session with a Workdash address and has a tracked issue titled "Fix the issue"
    When the user runs `workdash`
    Then the dashboard opens and shows "Fix the issue"

  @id:F-TUI-STARTUP-S009 @private_zellij_server
  Scenario: Reopen the dashboard from the shell where it quit
    Given the user is outside Zellij and has configured a conversational agent
    When the user starts a new Workdash session
    And presses `q` and runs `workdash` again in the dashboard pane's shell
    Then the dashboard opens in that same pane without replacing any panes
    And pressing `q` again returns to the same shell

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
    Then Workdash refuses and tells the user to run `workdash --dependencies` and start a new session from outside Zellij
