@feature:F-VIDEO-PREFLIGHT
Feature: Prepare a video scenario
  A director checks a recipe and sandbox before recording.

  @id:F-VIDEO-PREFLIGHT-S001
  Scenario: Check an approved scenario with a dedicated GitHub credential before capture
    Given a video recipe and an approved sandbox manifest
    When the director runs video preflight
    Then preflight passes local checks
    And CI workflow safety and execution and the remaining prerequisites are reported as unverified

  @id:F-VIDEO-PREFLIGHT-S007
  Scenario: Reject a sandbox without director safety attestations
    Given a video recipe and a sandbox missing a safety attestation
    When the director runs video preflight
    Then preflight rejects the missing safety attestation

  @id:F-VIDEO-PREFLIGHT-S006
  Scenario: Reject a failing baseline listing before capture
    Given a video recipe and an approved sandbox manifest
    And the baseline listing command fails
    When the director runs video preflight
    Then preflight rejects the baseline listing without exposing its output

  @id:F-VIDEO-PREFLIGHT-S002
  Scenario: Reject a repository outside the approved scope
    Given a video recipe and an unapproved sandbox manifest
    When the director runs video preflight
    Then preflight rejects the repository

  @id:F-VIDEO-PREFLIGHT-S003
  Scenario: Validate a declarative capture plan
    Given a video recipe with declarative capture actions
    When the director validates the video recipe
    Then the recipe is accepted without starting capture
    And the first-video plan includes the baseline release listing

  @id:F-VIDEO-PREFLIGHT-S004
  Scenario: Reject a dashboard configured outside the sandbox
    Given a video recipe and a dashboard configured for broad repository access
    When the director runs video preflight
    Then preflight rejects the dashboard configuration

  @id:F-VIDEO-PREFLIGHT-S005
  Scenario: Reject an unauthenticated or insufficiently privileged GitHub account
    Given a video recipe and an approved sandbox manifest
    And GitHub authentication cannot be verified
    When the director runs video preflight
    Then preflight rejects GitHub authentication
