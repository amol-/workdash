@feature:F-TUI-BRANCHDIFF-SPAWN
Feature: Review pull request changes from the dashboard
  Reopen a comparison from the dashboard to see changes against the latest available
  pull request base branch or, for an issue, the repository's default branch.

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

  @id:F-TUI-BRANCHDIFF-SPAWN-S003
  Scenario: Compare a contributor's changes with the selected release branch in the parent repository
    Given the selected pull request proposes changes from a fork into its parent and its linked issue already has a checkout
    When I press "e" and choose the branchdiff entry from the edit menu
    Then the new diff pane shows the parent release renderer and the contributor's proposed renderer side by side
    When the parent release branch incorporates the renderer changes and I open another comparison with that branch
    And I press "r" in the original diff pane
    Then the renderer is no longer listed as changed and the header still shows pull request #9
    When I open another comparison after the pull request is retargeted to the parent default branch
    Then that pane shows the default renderer and the contributor's proposed renderer side by side
    When the parent repository is unreachable and I reopen the comparison with its default branch from the dashboard
    Then that pane shows the default renderer and the contributor's proposed renderer side by side
    When I press "r" in the original diff pane
    Then the renderer is no longer listed as changed and the header still shows pull request #9
