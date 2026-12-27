@feature:F-TUI-REVIEW
Feature: Review a pull request from the dashboard
  If the reviewing account already has a pending review on the pull request,
  continue and submit that review with its existing comments instead of starting another.
  Starting a new review replaces earlier generated reports in the same working checkout.

  @id:F-CODING-REVIEW-S008
  Scenario: Start a review from the code menu
    Given an open pull request is available for review
    When the user presses `c`, `r`, then `2` to choose a review agent
    Then the code menu offers a choice of analysis agent
    And the dashboard shows a progress dialog until the review finishes
    And the dashboard reports the reviewed pull request with the agent that reviewed it

  @id:F-CODING-REVIEW-S009
  Scenario: A direct review runs in a temporary worktree and leaves the development worktree alone
    Given an open pull request is available for review
    And the pull request's worktree has uncommitted local changes
    When the user runs `workdash review owner/repo#PR-2`
    Then the review runs in a temporary worktree at the pull request head
    And the pull request's worktree keeps its local changes

  @id:F-CODING-REVIEW-S010
  Scenario: Review a contributor's pull request without disturbing earlier issue work
    Given an open pull request from a contributor fork closes an issue in the parent repository whose worktree is on a different branch
    And the issue worktree has uncommitted local changes
    When the user runs `workdash review owner/repo#PR-2`
    Then the review runs in a temporary worktree at the pull request head
    And the command reports that the review started and where to find its document
    And the issue worktree stays on its branch and keeps its local changes
