@feature:F-VIDEO-CAPTURE
Feature: Capture a sandboxed Workdash session
  A director records a real session with verifiable evidence.

  @id:F-VIDEO-CAPTURE-S001
  Scenario: Reject a live capture without an approved sandbox manifest
    Given a video recipe and an approved sandbox manifest
    When the director runs a live capture without a sandbox manifest
    Then capture rejects the run before starting a session

  @id:F-VIDEO-CAPTURE-S002
  Scenario: Reject a live capture outside the approved output directory
    Given a video recipe and an approved sandbox manifest
    When the director runs a live capture into an unapproved run directory
    Then capture rejects the run directory before starting a session

  @id:F-VIDEO-CAPTURE-S003
  Scenario: Rehearse a capture offline with a clearly labelled fixture
    Given the offline rehearsal fixture
    When the director runs an offline rehearsal capture
    Then the run keeps a labelled recording and a timestamped evidence journal
    And the run manifest marks the rehearsal mode so it cannot pass as a live recording

  @id:F-VIDEO-CAPTURE-S004
  Scenario: Keep a usable partial record when a step fails
    Given the offline rehearsal fixture
    And a video recipe with a screen wait that never succeeds
    When the director runs an offline rehearsal capture
    Then the run exits nonzero and preserves a valid partial recording
    And the timeline records the timeout and the run manifest is partial
