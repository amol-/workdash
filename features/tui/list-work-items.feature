@feature:F-TRIAGE-LIST
Feature: Triage work on the dashboard

  A comment-only review leaves a tracked pull request as VR unless a direct review is pending.

  @id:F-TRIAGE-LIST-S001
  Scenario: Pick up the suggested work from one dashboard
    Given the user has an authored pull request, a review request, an assigned issue, and other tracked work
    When the user opens the dashboard and uses "v" then "o" on the starred row
    Then all of that work is visible together
    And the starred item's GitHub page opens

  @id:F-TRIAGE-LIST-S018
  Scenario: Monitor the work autodispatch is doing
    Given the dashboard shows a leaf issue being worked on by autodispatch
    When autodispatch stops working on the leaf issue after its title changes
    Then the leaf issue shows its updated title and closed status without the working highlight

  @id:F-TRIAGE-LIST-S012
  Scenario Outline: Clear a reviewed pull request from the dashboard until there is more to review
    Given the dashboard lists a pull request from a tracked repository as VR
    And the user has since <verdict> on GitHub
    And <follow-up>
    When the user presses "r" to reload the reviewed pull request
    Then the pull request is <result>

    Examples:
      | verdict                   | follow-up                                                                | result       |
      | approved the pull request | the pull request was last updated at review time                        | absent       |
      | requested changes         | the pull request was last updated at review time                        | absent       |
      | approved the pull request | the pull request was updated after the review                           | listed as RV |
      | requested changes         | the pull request was updated after the review                           | listed as RV |
      | approved the pull request | the author re-requested the user's review without a later update        | listed as RV |

  @id:F-TRIAGE-LIST-S022
  Scenario: Find an older pull request that needs another review
    Given a pull request outside the user's tracked repositories has a new commit after their review
    And many more recently updated pull requests have not changed since the user's reviews
    When the user presses "r" to refresh the review queue
    Then the older pull request is listed for review and the unchanged pull requests stay hidden

  @id:F-TRIAGE-LIST-S013
  Scenario: Return to work using the pull request instead of its issue
    Given an open pull request closes an assigned issue
    And both the pull request and that issue are open work for the user
    When the user returns to the dashboard
    Then the pull request appears on the dashboard
    And the issue it closes does not appear on the dashboard

  @id:F-TRIAGE-LIST-S021
  Scenario: Recognize the issue a pull request addresses
    Given the suggested pull request closes issue 43210 and another closes no issue
    When the user opens the dashboard in a wide pane and then narrows it
    Then in the wide pane the suggested pull request's title starts with "* (IS 43210) "
    And the other pull request's title has no issue prefix
    And in the narrow pane the suggested pull request still shows its star and the start of its title, without the issue prefix

  @id:F-TRIAGE-LIST-S020
  Scenario: Hide repositories from the dashboard
    Given work items in `team/old`, `team/current`, and `archive/project`
    And the configuration excludes `Team/OLD` and `Archive/*`
    When the user opens the dashboard with these exclusions
    Then only `team/current` appears in the work table
    And no work item is marked as suggested

  @id:F-TRIAGE-LIST-S023
  Scenario: Refresh while searching for work
    Given the dashboard shows work matching a search
    When the user refreshes the dashboard
    Then the search remains active on the refreshed work
