@feature:F-CLI-DASHBOARD-LIFECYCLE
Feature: Start and reopen a persistent dashboard

  @id:F-STARTUP-ZELLIJ-WRAPPER-S008
  @id:F-STARTUP-ZELLIJ-WRAPPER-S017
  @id:F-STARTUP-ZELLIJ-WRAPPER-S011
  Scenario: Open a dashboard and restart it without losing shell work
    Given the user is outside Zellij and has not yet opened a Workdash session
    When the user launches `workdash` from the terminal
    Then the dashboard responds to `/` and its sibling shell accepts work
    When the user runs `workdash --refresh` in the sibling shell
    Then Workdash reports that the new options are ignored and leaves the original dashboard running
    When the user presses `q` in the dashboard and runs `workdash --debug` from another terminal
    Then the reopened dashboard is usable and the sibling shell still holds the user's work
    And the `dashboard` tab contains exactly one `workdash tui` pane: the reopened dashboard

  @id:F-STARTUP-ZELLIJ-WRAPPER-S027
  Scenario: Restart the dashboard when its tab holds only the stale pane
    Given the user is outside Zellij and has not yet opened a Workdash session
    When the user launches `workdash` from the terminal
    Then the dashboard responds to `/` and its sibling shell accepts work
    When the user opens another tab, closes the dashboard tab's shell pane, quits the dashboard, and runs `workdash --debug`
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
    Then Workdash exits with an error that `--host` and `WORKDASH_HOST` cannot be combined
