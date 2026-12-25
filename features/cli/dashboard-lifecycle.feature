@feature:F-CLI-DASHBOARD-LIFECYCLE
Feature: Start and reopen a persistent dashboard

  Return to your dashboard and conversational assistant without losing
  ongoing work, even after quitting from a renamed dashboard tab. Preserve
  work-group layouts and keep assistant failure output available while
  another terminal is attached.

  @id:F-CLI-DASHBOARD-LIFECYCLE-S036 @private_zellij_server
  Scenario: Use the CLI in a new pane after reopening an exited session
    Given a Workdash Zellij session has exited and Workdash knows its original address
    When the user reopens Workdash at that address and runs `workdash info` in a new pane without specifying an address
    Then `workdash info` reports the reopened session
    And the saved work tab and its command are still available

  @id:F-CLI-DASHBOARD-LIFECYCLE-S037 @private_zellij_server
  Scenario: Recover an exited session whose address Workdash does not know
    Given an exited Workdash Zellij session has no known original address and the user has not granted Workdash plugin permissions
    When the user tries to reopen that session with `workdash --host`
    Then Workdash refuses, leaves the session exited, and explains how to restore it at its original address or delete it to start fresh
    When the user restores the session with Zellij using the original address
    Then the saved work tab and its command are still available
    When the user tries to start Workdash at a different address from a restored pane
    Then Workdash refuses to start at the different address
    When the user starts Workdash from the restored work tab and runs `workdash info` in a new pane without specifying an address
    Then `workdash info` reports the reopened session
    When the user attaches to Zellij, selects the tab containing the reopened dashboard, and presses Space there
    And the user shows floating panes and selects the Workdash permission pane
    Then Zellij opens the Workdash permission pane in that tab

  @id:F-CLI-DASHBOARD-LIFECYCLE-S038 @private_zellij_server
  Scenario: Remove a reserved address setting before opening Workdash
    Given the user's Zellij configuration sets "WORKDASH_HOST"
    When the user starts Workdash from outside Zellij
    Then Workdash refuses and tells the user to remove the variable from the Zellij configuration
    When the user removes the setting and starts Workdash again
    Then the dashboard serves the selected address

  @id:F-CLI-DASHBOARD-LIFECYCLE-S039 @private_zellij_server
  Scenario Outline: Keep the same Zellij socket directory in the dashboard and the launching terminal
    Given the user's Zellij configuration sets "<setting>" so panes would use a different Zellij socket directory than the launching terminal
    When the user starts Workdash from outside Zellij
    Then Workdash refuses and tells the user to set the socket directory in the launching terminal
    When the user removes the setting and starts Workdash again
    Then the dashboard serves the selected address

    Examples:
      | setting           |
      | ZELLIJ_SOCKET_DIR |
      | XDG_RUNTIME_DIR   |

  @id:F-CLI-DASHBOARD-LIFECYCLE-S033
  Scenario: Get upgrade instructions when the installed Zellij is too old
    Given the user has Zellij 0.45.1
    When the user runs `workdash` from outside Zellij
    Then Workdash refuses to launch and tells the user to run `workdash --dependencies`

  @id:F-CLI-DASHBOARD-LIFECYCLE-S034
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
    And approves Workdash's first Zellij permission prompt
    Then the dashboard responds to `/` and the user types text in the conversational agent pane
    When the user quits the dashboard, detaches, and runs `workdash --debug` from another terminal
    Then the reopened dashboard is usable and the existing conversational agent pane remains open
    And the `dashboard` tab contains the reopened dashboard above the conversational agent

  @id:F-STARTUP-ZELLIJ-WRAPPER-S017
  Scenario: Refresh from a sibling shell without replacing the running dashboard
    Given the user is outside Zellij and has configured a conversational agent
    And a dashboard is running alongside a sibling shell
    Then the dashboard responds to `/` and its sibling shell accepts work
    When the user runs `workdash --refresh` in the sibling shell
    Then Workdash reports that the new options are ignored and leaves the original dashboard running
    When the user quits the dashboard, detaches, and runs `workdash --debug` from another terminal
    Then the reopened dashboard is usable and the sibling shell still holds the user's work in the `user` tab
    And the `dashboard` tab contains the reopened dashboard above the conversational agent

  @id:F-STARTUP-ZELLIJ-WRAPPER-S027
  Scenario: Recreate the dashboard after closing its tab and detaching
    Given the user is outside Zellij and has configured a conversational agent
    When the user launches `workdash` from the terminal
    And approves Workdash's first Zellij permission prompt
    Then the dashboard responds to `/` and the user types text in the conversational agent pane
    When the user quits the dashboard, closes its tab, detaches from Zellij, and runs `workdash --debug` from another terminal
    Then the `dashboard` tab contains the reopened dashboard above a new configured conversational agent

  @id:F-STARTUP-ZELLIJ-WRAPPER-S015
  Scenario: Start a second dashboard on a different port
    Given the dashboard is running at the selected address
    When the user sets `WORKDASH_HOST` to a free address and reruns `workdash` from another terminal
    Then `workdash info` reports the session named after the new port at the new address and the original session at the selected address

  @id:F-STARTUP-ZELLIJ-WRAPPER-S026
  Scenario: Refuse to combine `--host` with `WORKDASH_HOST`
    Given the user has `WORKDASH_HOST` set to "127.0.0.1:9000" outside Zellij
    When the user runs `workdash --host 127.0.0.1:9001`
    Then Workdash exits with a usage error naming both addresses and explaining that `WORKDASH_HOST` already fixes the session address

  @id:F-CLI-DASHBOARD-LIFECYCLE-S030
  Scenario: Refuse to start a dashboard at an address served by another session
    Given a dashboard in another Zellij session is serving the selected address
    When the user launches Workdash at the selected address from outside Zellij
    Then Workdash refuses and names the session already serving the address

  @id:F-CLI-DASHBOARD-LIFECYCLE-S031
  Scenario: Use a secondary listener for commands, not to reopen the dashboard
    Given the dashboard is running with a secondary listener on the same port
    Then `workdash info` can reach the dashboard through the secondary listener
    When the user runs `workdash --host` from another terminal with a different host on the same port
    Then Workdash refuses, names both addresses, and leaves the original dashboard running
    When the user presses `q` in the dashboard and retries the same launch
    Then Workdash still refuses, names both addresses, and leaves the existing panes unchanged
    And `workdash info` cannot reach the stopped dashboard

  @id:F-CLI-DASHBOARD-LIFECYCLE-S035
  Scenario: Reopen a dashboard from its original session after upgrading
    Given the dashboard is running at the selected address
    And the user quit Workdash 0.7.0 before upgrading, leaving its panes open
    When the user runs `workdash --host` from another terminal with a different host on the same port
    Then Workdash leaves the panes unchanged and tells the user to reopen it from a pane that inherited `WORKDASH_HOST`
    When the user runs `workdash` in a pane that inherited the address
    Then the dashboard serves the original address and preserves the other panes

  @id:F-STARTUP-ZELLIJ-WRAPPER-S028
  Scenario: Start a conversational agent in a new dashboard session
    Given the user has configured a conversational agent
    When the user starts a new Workdash session
    Then the dashboard is above the conversational agent in the work directory, prompted to help manage Workdash projects using its CLI and control skill

  @id:F-STARTUP-ZELLIJ-WRAPPER-S029
  Scenario: Restore the assistant without replacing a running dashboard
    Given a Workdash session has a running dashboard and a legacy shell pane but no assistant pane
    When the user detaches and opens Workdash again
    Then the original dashboard remains above a new configured conversational agent in the `dashboard` tab
    And the legacy shell stays open in the `user` tab

  @id:F-CLI-DASHBOARD-LIFECYCLE-S001
  Scenario: Reopen after renaming the dashboard tab and its assistant pane
    Given the user is outside Zellij and has configured a conversational agent
    When the user launches `workdash` from the terminal
    And approves Workdash's first Zellij permission prompt
    Then the dashboard responds to `/` and the user types text in the conversational agent pane
    When the user renames the dashboard tab and its assistant pane and opens Workdash again
    Then the original tab is named `dashboard` again and the renamed assistant still holds the user's work below the original dashboard

  @id:F-CLI-DASHBOARD-LIFECYCLE-S040 @private_zellij_server
  Scenario: Inspect a failed assistant without losing the running dashboard
    Given the user has configured a conversational agent
    When the user starts a new Workdash session
    And approves Workdash's first Zellij permission prompt
    And the user closes the assistant and reopens Workdash but the assistant fails to start
    Then the original dashboard is still usable and the assistant pane shows its startup failure

  @id:F-CLI-DASHBOARD-LIFECYCLE-S042 @private_zellij_server
  Scenario: Find out why a stopped dashboard cannot reopen
    Given the user has configured a conversational agent
    And the dashboard is configured with a secondary listener
    When the user starts a new Workdash session
    And approves Workdash's first Zellij permission prompt
    And quits the dashboard and detaches
    And another program takes the dashboard's secondary listener address
    When the user runs `workdash` to reopen the session
    Then the command fails and names the occupied address
    And the conversational agent is still running

  @id:F-CLI-DASHBOARD-LIFECYCLE-S043 @private_zellij_server
  Scenario: Restore the dashboard after moving it beside a work shell
    Given the user has configured a conversational agent
    When the user starts a new Workdash session
    And approves Workdash's first Zellij permission prompt
    And closes the assistant and moves the dashboard pane beside a work shell
    When the user detaches and opens Workdash again
    Then the original dashboard remains above a new configured conversational agent in the `dashboard` tab
    And the user's work shell stays in its own tab with its work intact

  @id:F-CLI-DASHBOARD-LIFECYCLE-S044 @private_zellij_server
  Scenario: Keep work in an existing user tab separate from dashboard cleanup
    Given the user has configured a conversational agent
    And a saved Workdash session has a work tab named `user` and a spare dashboard shell
    When the user opens Workdash again
    Then Workdash warns that it cannot safely reuse the `user` tab
    And the original `workdash user shell` stays open in the `user` tab and the spare shell stays open in the `dashboard` tab

  @id:F-CLI-DASHBOARD-LIFECYCLE-S041 @private_zellij_server
  Scenario: Defer dashboard cleanup while another terminal is attached
    Given the user is outside Zellij and has configured a conversational agent
    And a dashboard is running alongside a sibling shell
    Then the dashboard responds to `/` and its sibling shell accepts work
    When the user opens Workdash from a second terminal without detaching the first
    Then Workdash warns that moving panes and restoring the assistant must wait
    And the original dashboard and shell remain available
