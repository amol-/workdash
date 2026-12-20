@feature:F-CLI-DASHBOARD-LIFECYCLE
Feature: Start and reopen a persistent dashboard

  After reopening an exited session at its original address, the user can run
  `workdash info` from a new pane without specifying an address again.

  Scenario: Keep the dashboard and agent running when the first terminal closes
    Given the user configured Zellij to quit when a terminal closes
    When the user starts a new Workdash session
    And the first terminal closes unexpectedly
    Then the dashboard is still serving its address and the original agent pane is still open

  @id:F-STARTUP-ZELLIJ-WRAPPER-S008
  @id:F-STARTUP-ZELLIJ-WRAPPER-S011
  Scenario: Restart the dashboard while preserving the conversational agent pane
    Given the user is outside Zellij and has configured a conversational agent
    When the user launches `workdash` from the terminal
    Then the dashboard responds to `/` and the user types text in the conversational agent pane
    When the user presses `q` in the dashboard and runs `workdash --debug` from another terminal
    Then the reopened dashboard is usable and the existing conversational agent pane remains open
    And the `dashboard` tab contains exactly one `workdash tui` pane: the reopened dashboard

  @id:F-STARTUP-ZELLIJ-WRAPPER-S017
  Scenario: Refresh from a sibling shell without replacing the running dashboard
    Given the user is outside Zellij and has configured a conversational agent
    And a dashboard is running alongside a sibling shell
    Then the dashboard responds to `/` and its sibling shell accepts work
    When the user runs `workdash --refresh` in the sibling shell
    Then Workdash reports that the new options are ignored and leaves the original dashboard running
    When the user presses `q` in the dashboard and runs `workdash --debug` from another terminal
    Then the reopened dashboard is usable and the sibling shell still holds the user's work
    And the `dashboard` tab contains exactly one `workdash tui` pane: the reopened dashboard

  @id:F-STARTUP-ZELLIJ-WRAPPER-S027
  Scenario: Restart the dashboard when its tab holds only the stale pane
    Given the user is outside Zellij and has configured a conversational agent
    When the user launches `workdash` from the terminal
    Then the dashboard responds to `/` and the user types text in the conversational agent pane
    When the user opens another tab, closes the dashboard tab's agent pane, quits the dashboard, and runs `workdash --debug`
    Then the `dashboard` tab is recreated with exactly one `workdash tui` pane: the reopened dashboard

  @id:F-STARTUP-ZELLIJ-WRAPPER-S015
  Scenario: Start a second dashboard on a different port
    Given the dashboard is running at the selected address
    When the user sets `WORKDASH_HOST` to a free address and reruns `workdash` from another terminal
    Then `workdash info` reports the session named after the new port at the new address and the original session at the selected address

  @id:F-STARTUP-ZELLIJ-WRAPPER-S026
  Scenario: Refuse to combine `--host` with `WORKDASH_HOST`
    Given the dashboard is running at the selected address
    When the user runs `workdash --host` with a free port while `WORKDASH_HOST` is set
    Then Workdash exits with a usage error naming both addresses and explaining that `WORKDASH_HOST` already fixes the session address

  @id:F-CLI-DASHBOARD-LIFECYCLE-S030
  Scenario: Refuse to start a dashboard at an address served by another session
    Given a dashboard in another Zellij session is serving the selected address
    When the user launches Workdash at the selected address from outside Zellij
    Then Workdash refuses and names the session already serving the address

  @id:F-CLI-DASHBOARD-LIFECYCLE-S031
  Scenario: Keep a running dashboard when a new launch requests the same port on another host
    Given the dashboard is running at the selected address
    When the user runs `workdash --host` from another terminal with a different host on the same port
    Then Workdash refuses, names both addresses, and leaves the original dashboard running
    When the user presses `q` in the dashboard and retries the same launch
    Then Workdash still refuses, names both addresses, and leaves the existing panes unchanged

  Scenario: Reopen a dashboard from its original session after upgrading
    Given the dashboard is running at the selected address
    And the dashboard quit before the upgrade, leaving its panes open without a remembered session address
    When the user runs `workdash --host` from another terminal with a different host on the same port
    Then Workdash refuses, names the session, and tells the user to reopen it from a pane that inherited `WORKDASH_HOST`
    And the existing panes remain unchanged
    When the user runs `workdash` in a pane that inherited the address
    Then the dashboard serves the original address and preserves the other panes

  @id:F-STARTUP-ZELLIJ-WRAPPER-S028
  Scenario: Start a conversational agent in a new dashboard session
    Given the user has configured a conversational agent
    When the user starts a new Workdash session
    Then the dashboard is above the conversational agent in the work directory, prompted to help manage Workdash projects using its CLI and control skill

  @id:F-STARTUP-ZELLIJ-WRAPPER-S029
  Scenario: Reattach without starting another conversational agent
    Given a Workdash session already exists with a legacy shell pane
    When the user opens Workdash again
    Then Workdash reuses the existing session without launching a conversational agent
