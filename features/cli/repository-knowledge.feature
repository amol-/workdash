@feature:F-CLI-REPOSITORY-KNOWLEDGE
Feature: Share repository knowledge with Joplin

  @id:F-CLI-REPOSITORY-KNOWLEDGE-S001
  Scenario: Read analysis and share notes with a coding agent
    Given Workdash has an analysis for a repository
    When I sync Joplin with the running Workdash dashboard
    Then I can read the analysis in the repository analyses notebook
    When I refresh Workdash and it shows work for another repository with no notes or analyses
    And I sync Joplin again
    Then the newly listed repository has a notes notebook in Joplin
    When I add a note to that notebook and sync
    Then a coding agent can find the note in the repository notes directory

  @id:F-CLI-REPOSITORY-KNOWLEDGE-S002
  Scenario: Trash a read-only analysis in Joplin without blocking sync
    Given Workdash has an analysis for a repository
    When I sync Joplin with the running Workdash dashboard
    And I trash the analysis in Joplin and sync
    Then the analysis file on disk is unchanged
    When I add a note in Joplin and sync
    Then the note is stored in the repository notes directory
