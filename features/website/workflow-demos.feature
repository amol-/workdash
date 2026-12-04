@feature:F-WEBSITE-WORKFLOW-DEMOS
Feature: Follow a realistic work item through the website demos

  @id:F-WEBSITE-WORKFLOW-DEMOS-S001
  Scenario: Read a complete issue in the terminal viewer demo
    When a visitor opens the issue viewer demo on the Work page
    Then they can read issue #42's context, expected behavior, and acceptance criteria for improving contributor handoffs

  @id:F-WEBSITE-WORKFLOW-DEMOS-S002
  Scenario: Read an analysis of the same issue
    When a visitor opens the cached analysis demo on the Work page
    Then they can read findings, a proposed approach, and verification steps for the same issue #42

  @id:F-WEBSITE-WORKFLOW-DEMOS-S003
  Scenario: Follow issue #42 from implementation to merge
    When a visitor watches "From issue to merged pull request"
    Then they see Workdash above a staged Claude Code session actively working on issue #42's handoff guide
    And they see the pull request go through review and merge, closing the issue
