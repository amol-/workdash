@feature:F-TUI-AUTODISPATCH
Feature: Control autodispatch from the dashboard

  @id:F-AUTODISPATCH-S013
  Scenario: Start autodispatch from an issue in the dashboard
    Given a ready issue selected in the dashboard and another item to triage
    And the default coding agent cannot analyze but another agent can code and analyze
    When the user presses d, chooses agent 1, and uses / to find the other item once work begins
    Then an autodispatch session launches that issue with the compatible agent
    And the dashboard has announced the start and shows the other item while autodispatch continues

  @id:F-AUTODISPATCH-S020 @id:F-CODING-AUTOCLOSE-S019
  Scenario: Guide a blocked agent from the dashboard
    Given a blocked autodispatch session visible in dashboard progress
    When the user presses Shift+Tab and f, then types guidance directly into the focused agent pane
    Then the dashboard shows that the session has resumed

  @id:F-AUTODISPATCH-S021
  Scenario: Stop a blocked session from the dashboard
    Given a blocked autodispatch session visible in dashboard progress
    When the user presses Shift+Tab and s to stop the blocked session
    Then the session disappears from progress
    And its agent pane closes and its worktree is preserved

  @id:F-AUTODISPATCH-S028
  Scenario: Cancel choosing an autodispatch agent
    Given a ready issue selected in the dashboard
    When the user presses d and then Escape to cancel agent selection
    Then the work table is available again and no autodispatch session starts

  @id:F-AUTODISPATCH-S005
  Scenario: Start autodispatch from an authored pull request linked to an issue in another repository
    Given an authored pull request selected in the dashboard linked only to an issue in another repository
    When the user presses d and chooses an autodispatch agent
    Then an autodispatch session launches that linked issue

  @id:F-AUTODISPATCH-S007
  Scenario Outline: Start a session for a linked issue that is not ready
    Given an authored pull request linked to an issue that is not ready
    When the user <starts autodispatch>
    Then an autodispatch session starts for the linked issue
    And the dashboard reports that no work is available to dispatch

    Examples:
      | starts autodispatch                               |
      | presses d and chooses an autodispatch agent       |
      | runs `workdash autodispatch other/repo#ISSUE-3`   |

  @id:F-AUTODISPATCH-S027
  Scenario: Report when an issue has no ready work because of a dependency
    Given an issue blocked by an open dependency awaiting review selected in the dashboard
    When the user presses d and chooses an autodispatch agent
    Then an autodispatch session starts for the selected issue
    And the dashboard reports that the issue is blocked by its open dependency

  @id:F-AUTODISPATCH-S032
  Scenario: Inspect an active review from dashboard progress
    Given an autodispatch session is reviewing after its coding pane closes
    When the user presses Shift+Tab and f on the session in progress
    Then the active review pane is focused

  @id:F-AUTODISPATCH-S030
  Scenario: Clear a failed session from dashboard progress
    Given a failed autodispatch session is visible in progress
    When the user presses Shift+Tab and s on the failed session
    Then the failed session disappears from progress

  @id:F-AUTODISPATCH-S071
  Scenario: Retry a failed session from dashboard progress
    Given a failed autodispatch session with its own agent, group, and automerge is visible in progress
    When the user presses Shift+Tab and r on the failed session
    Then the progress shows the replacement session instead of the failure
    And the replacement keeps the failed session's scope, agent, group, and automerge

  @id:F-AUTODISPATCH-S072
  Scenario: Retry resumes the whole scope of a session that failed on one of its items
    Given a failed autodispatch session that was working on an item within its scope
    When the user presses Shift+Tab and r on the failed session
    Then the replacement session keeps the original scope instead of narrowing to that item

  @id:F-AUTODISPATCH-S073
  Scenario: Retry stays available when the retried session fails again
    Given a failed autodispatch session whose retry fails again with a new error
    When the user presses Shift+Tab and r on the failed session and the retry fails again
    Then the progress shows the new error instead of the old one
    And the progress actions still offer Retry

  @id:F-AUTODISPATCH-S034
  Scenario: Change automerge for the session selected in progress
    Given the work table has an issue selected and progress shows its session and another issue's session
    When the user presses Shift+Tab to move to session progress, Down and m to change automerge, then Tab to return to the work table
    Then on entering session progress, Focus, Merge and Stop appear directly below it in place of the work table actions
    And only the selected progress session changes and the dashboard identifies it
    And on returning to the work table, its actions reappear and the session progress actions disappear

  @id:F-AUTODISPATCH-S058
  Scenario: The work table offers no merge toggle
    Given an autodispatch session for the selected dashboard work
    When the user presses m in the work table
    Then the work table offers no automerge action and the key has no effect
    And the session's automerge stays unchanged

  @id:F-AUTODISPATCH-S022
  Scenario: Leave a pull request open by turning automerge back off
    Given an autodispatch session for the selected dashboard work
    When the user presses Shift+Tab and m to turn automerge on, then m to turn it back off
    Then the dashboard reports and displays both changes
    When its completed pull request has been reviewed successfully
    Then the pull request is left open

  @id:F-AUTODISPATCH-S053
  Scenario Outline: Review a selected pull request in a temporary worktree
    Given an authored pull request awaiting review is selected and another pull request also closes its issue
    And the linked issue's checkout is <checkout>
    When the user presses d, chooses an autodispatch agent, and enables automerge
    Then the session is scoped to the linked issue and reviews the selected pull request
    And the review runs in a temporary worktree at the selected pull request's head
    And the linked issue's checkout is left untouched

    Examples:
      | checkout                               |
      | not yet created                        |
      | already on the selected request branch |

  @id:F-AUTODISPATCH-S055
  Scenario: Review a selected pull request without disturbing its earlier checkout
    Given an authored pull request awaiting review is selected and another pull request also closes its issue
    And the selected pull request already has a checkout from before the issue was linked
    When the user presses d, chooses an autodispatch agent, and enables automerge
    Then the session is scoped to the linked issue and reviews the selected pull request
    And the review runs in a temporary worktree at the selected pull request's head
    And the pull request's checkout is left untouched

  @id:F-AUTODISPATCH-S049
  Scenario: Resume the selected pull request when two close the same issue
    Given an authored pull request awaiting review is selected and another pull request also closes its issue
    And the only local checkout is the issue checkout on the other pull request's branch
    When the user presses d, chooses an autodispatch agent, and enables automerge
    Then the session is scoped to the linked issue and reviews the selected pull request
    And the other pull request's checkout stays untouched

  @id:F-AUTODISPATCH-S033
  Scenario: Choose automerge before starting a session
    Given a ready issue selected in the dashboard
    When the user presses d, chooses an agent, and enables automerge
    Then the autodispatch session starts with automerge enabled

  @id:F-AUTODISPATCH-S057
  Scenario: Enable automerge while repository work is running
    Given repository autodispatch is fixing a pull request while another awaits review
    When the user enables automerge in session progress
    And the repair finishes and its pull request is merged
    Then the session picks the pull request awaiting review next

  @id:F-AUTODISPATCH-S059
  Scenario: Restarting autodispatch replaces the finished row in dashboard progress
    Given a finished autodispatch session is visible in dashboard progress
    When the user starts autodispatch again on the same target from the dashboard
    Then the progress list shows only the new session for that target
    And a finished session for a different target is still listed

  @id:F-AUTODISPATCH-S062
  Scenario: See a queued session in dashboard progress
    Given a queued autodispatch session visible in dashboard progress
    Then the progress row shows the session queued with its scope and the item it waits behind

  @id:F-AUTODISPATCH-S078
  Scenario Outline: Repair the published pull request after a queue wait
    Given the selected <selection> points to a failing pull request whose clean checkout is behind
    And another autodispatch session is working on `owner/repo#ISSUE-2`, which blocks `owner/repo#ISSUE-1`
    When the user presses d and chooses an autodispatch agent
    Then the progress row shows the session queued with its scope and the item it waits behind
    When another commit is pushed but GitHub still shows the earlier commit with failing checks
    And the blocking issue closes
    Then a coding agent is asked to fix the failing checks and starts from the commit GitHub showed

    Examples:
      | selection    |
      | issue        |
      | pull request |

  @id:F-AUTODISPATCH-S063
  Scenario: Stop a queued session from the dashboard
    Given a queued autodispatch session visible in dashboard progress
    When the user presses Shift+Tab and s to stop the queued session
    Then the session disappears from progress

  @id:F-AUTODISPATCH-S067
  Scenario Outline: The progress timer counts seconds in the current iteration
    Given an autodispatch session that has worked on `owner/repo#ISSUE-1` for two minutes in dashboard progress
    When the session starts its next iteration on `<issue>`
    Then dashboard progress shows `2/0s` for that issue

    Examples:
      | issue              |
      | owner/repo#ISSUE-1 |
      | owner/repo#ISSUE-2 |
