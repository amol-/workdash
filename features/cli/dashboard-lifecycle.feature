@feature:F-CLI-DASHBOARD-LIFECYCLE
Feature: Start and reopen a persistent dashboard

  Workdash restores the vertical split in dashboards it creates. If Zellij
  cannot safely restore that split, Workdash warns and keeps the returning
  terminal attached without replacing either running pane.

  If extra panes cannot be moved, Workdash warns, leaves those panes in place,
  and keeps the returning terminal attached. It still restores a missing
  assistant when it can split the dashboard without affecting the extra panes.

  When starting at an alternate address on the same port, Workdash reuses the
  running dashboard without replacing it if it can locate it. It may move panes
  to restore the dashboard layout. If it cannot record the dashboard address,
  Workdash warns that reuse at another address is not guaranteed. It refuses to
  start another dashboard if it cannot tell whether the previous one is still
  running. If the dashboard is still loading its initial work items, Workdash
  reports that startup is in progress rather than opening a second one.

  @id:F-STARTUP-ZELLIJ-WRAPPER-S008
  @id:F-STARTUP-ZELLIJ-WRAPPER-S011
  Scenario: Restart the dashboard while preserving the conversational agent pane
    Given the user is outside Zellij and has configured a conversational agent
    When the user launches `workdash` from the terminal
    Then the dashboard responds to `/` and the user types text in the conversational agent pane
    When the user presses `q` in the dashboard and runs `workdash --debug` from another terminal
    Then the reopened dashboard is usable and the existing conversational agent pane remains open
    And the `dashboard` tab contains the running `workdash tui` pane above the existing running `workdash assistant` pane

  @id:F-STARTUP-ZELLIJ-WRAPPER-S017
  Scenario: Refresh from a sibling shell without replacing the running dashboard
    Given the user is outside Zellij and has configured a conversational agent
    And a dashboard is running alongside a sibling shell
    Then the dashboard responds to `/` and its sibling shell accepts work
    When the user runs `workdash --refresh` in the sibling shell
    Then Workdash reports that the new options are ignored and leaves the original dashboard running
    When the user presses `q` in the dashboard and runs `workdash --debug` from another terminal
    Then the reopened dashboard is usable and the sibling shell still holds the user's work in the `user` tab
    And the `dashboard` tab contains the running `workdash tui` pane above the running `workdash assistant` pane

  @id:F-STARTUP-ZELLIJ-WRAPPER-S027
  Scenario: Restart the dashboard when its tab holds only the stale pane
    Given the user is outside Zellij and has configured a conversational agent
    When the user launches `workdash` from the terminal
    Then the dashboard responds to `/` and the user types text in the conversational agent pane
    When the user opens another tab, closes the dashboard tab's agent pane, quits the dashboard, and runs `workdash --debug`
    Then the `dashboard` tab contains the reopened `workdash tui` pane above a new running `workdash assistant` pane using the configured conversational agent

  @id:F-STARTUP-ZELLIJ-WRAPPER-S015
  Scenario: Start a second dashboard on a different port
    Given the dashboard is running at the selected address
    When the user sets `WORKDASH_HOST` to a free address and reruns `workdash` from another terminal
    Then `workdash info` reports the session named after the new port at the new address and the original session at the selected address

  @id:F-STARTUP-ZELLIJ-WRAPPER-S033
  Scenario Outline: Restore the assistant without changing the address of a running dashboard
    Given the user started Workdash with `--host` in an existing Zellij session and the assistant pane is closed
    When the user reruns Workdash with a different address using `<address option>` in the same session
    Then the original dashboard remains running at its original address above a new assistant pane
    And `workdash info` in the new assistant pane reaches the original dashboard without `--host`

    Examples:
      | address option |
      | --host         |
      | WORKDASH_HOST  |

  @id:F-STARTUP-ZELLIJ-WRAPPER-S026
  Scenario: Refuse to combine `--host` with `WORKDASH_HOST`
    Given the dashboard is running at the selected address
    When the user runs `workdash --host` with a free port while `WORKDASH_HOST` is set
    Then Workdash exits with an error that `--host` and `WORKDASH_HOST` cannot be combined

  @id:F-STARTUP-ZELLIJ-WRAPPER-S028
  Scenario: Start a conversational agent in a new dashboard session
    Given the user has configured a conversational agent
    When the user starts a new Workdash session
    Then the dashboard appears above the configured conversational agent in the work directory, ready to help manage Workdash projects

  @id:F-STARTUP-ZELLIJ-WRAPPER-S029
  Scenario: Restore the assistant when reattaching to a session with a legacy shell
    Given a Workdash session already exists with a running dashboard and a legacy shell pane but no assistant pane
    When the user opens Workdash again
    Then the existing dashboard remains running above a new `workdash assistant` pane using the configured conversational agent in the `dashboard` tab
    And the legacy shell remains running with its work in the `user` tab

  @id:F-STARTUP-ZELLIJ-WRAPPER-S030
  Scenario: Return to the dashboard split after maximizing the dashboard
    Given Workdash created the `dashboard` tab and it has a running `workdash tui` pane and a running `workdash assistant` pane containing the user's work
    When the user maximizes the dashboard and runs `workdash` from another tab in the same terminal
    Then that terminal focuses the same running `workdash tui` pane above the same running `workdash assistant` pane
    And the assistant still holds the user's work

  @id:F-STARTUP-ZELLIJ-WRAPPER-S031
  Scenario: Return to a cleaned-up dashboard
    Given a Workdash session has exited panes titled `workdash tui` and `workdash assistant`
    And the session has other running panes containing the user's work
    And the user is in another tab
    When the user opens Workdash again
    Then the returning terminal focuses the dashboard with the exited panes closed and the other running panes moved to the `user` tab
    And the moved panes remain running without losing their work
    And the `dashboard` tab presents a running `workdash tui` pane above a running `workdash assistant` pane using the configured conversational agent
    And the returning terminal stays attached to the session

  @id:F-STARTUP-ZELLIJ-WRAPPER-S032
  Scenario: Preserve work layouts when cleaning up the dashboard
    Given a Workdash session has group and item layouts with running panes containing the user's work and an extra shell in the `dashboard` tab
    When the user opens Workdash again
    Then the `dashboard` tab presents a running `workdash tui` pane above a running `workdash assistant` pane
    And the extra shell remains running with its work in the `user` tab
    And the group and item layouts and their running panes remain unchanged
