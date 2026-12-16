@feature:F-CLI-REPOSITORY-KNOWLEDGE
Feature: Share repository knowledge with Joplin

  @id:F-CLI-REPOSITORY-KNOWLEDGE-S001
  Scenario: Read analysis and share notes with a coding agent
    Given Workdash has an analysis for a repository
    When I sync Joplin with the running Workdash dashboard
    Then I can read the analysis in the repository analyses notebook
    When I add a note to the repository notes notebook and sync
    Then a coding agent can find the note in the repository notes directory
