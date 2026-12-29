@feature:F-TUI-BRANCHDIFF-SPAWN
Feature: Review pull request changes from the dashboard

  @id:F-TUI-BRANCHDIFF-SPAWN-S001
  Scenario: Compare the selected pull request with its release branch
    Given the selected pull request updates the renderer on a release branch
    When I press "e" and choose the branchdiff entry from the edit menu
    Then the new diff pane shows the release renderer and the proposed renderer side by side

  @id:F-TUI-BRANCHDIFF-SPAWN-S002
  Scenario: Keep the selected fork pull request in view while refreshing its diff
    Given the selected pull request number 9 updates the renderer from a fork
    When I press "e" and choose the branchdiff entry from the edit menu
    Then the new diff pane shows the release renderer and the proposed renderer side by side
    And the header shows passing CI and approval for pull request #9 from the base repository
    When GitHub reports a new title, failing CI, and changes requested for the selected pull request and I press "r" in the diff pane
    Then the header shows the new title, failing CI, and changes requested for pull request #9 from the base repository
    When GitHub can no longer find the selected pull request and I press "r" in the diff pane
    Then the header reports that the selected pull request is unavailable instead of showing the fork's pull request
