@feature:F-TRACK-MENU
Feature: Group list-management actions in the track menu

  The track menu groups the actions that manage the work list itself:
  including work by URL, capturing a todo, and pinning an item so it stays
  at the top of the list regardless of when it was last updated.

  @id:F-TRACK-MENU-S001
  Scenario: Open the track menu for the selected item
    Given the TUI has a work item selected
    When the user opens the track menu with "t"
    Then the track menu offers include, todo, and pin for the selected item

  @id:F-TRACK-MENU-S002
  Scenario: Pin the selected item to the top of the work list
    Given the dashboard lists an older issue below a recently updated pull request
    When the user selects the older issue, opens the track menu with "t", and pins with "p"
    Then the issue is the first row with a dot before its title
    And the dashboard reports that the issue is pinned
    And the stored pins contain the issue

  @id:F-TRACK-MENU-S003
  Scenario: Unpin the selected item
    Given the dashboard lists a pinned issue at the top of the work list
    When the user opens the track menu with "t" and unpins with "p"
    Then the issue loses its dot and returns to its place by update date
    And the stored pins no longer contain the issue

  @id:F-TRACK-MENU-S004
  Scenario: Forget a pin when a refresh no longer lists the item
    Given the dashboard lists an included pull request pinned in the stored pins
    And the pull request has since closed on GitHub
    When the user presses "r" and the refreshed list no longer contains the pull request
    Then the pull request is no longer listed
    And the stored pins no longer contain the pull request
