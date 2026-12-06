@feature:F-VIDEO-REVIEW
Feature: Produce an evidence-backed private review package

  @id:F-VIDEO-REVIEW-S001
  Scenario: A director builds a review package that still requires human approval
    Given a reviewed video edit with a rendered video
    When the director generates private review evidence and measures quality
    Then the review directory holds beat frames, cut frames, a contact sheet and real-frame thumbnails
    And the quality report records measured checks and keeps manual review pending
    And the review package is private and cannot be overwritten
    And the sanitized evidence summary omits private evidence content

  @id:F-VIDEO-REVIEW-S002
  Scenario: A video that does not match the edit fails the measured checks
    Given a reviewed video edit with a mismatched rendered video
    When the director measures quality of the mismatched video
    Then the quality report records failures and marks the timing check failed
