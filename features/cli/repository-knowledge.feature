@feature:F-CLI-REPOSITORY-KNOWLEDGE
Feature: Share repository knowledge with Joplin

  @id:F-CLI-REPOSITORY-KNOWLEDGE-S001
  Scenario: Read analysis and share notes with a coding agent
    Given Workdash has an analysis for a repository
    When I sync Joplin with the running Workdash dashboard
    Then I can read the analysis in the repository analyses notebook
    When I add a note to the repository notes notebook and sync
    Then a coding agent can find the note in the repository notes directory

  @id:F-CLI-REPOSITORY-KNOWLEDGE-S002
  Scenario: Start taking notes for a repository on the dashboard
    Given the dashboard shows a repository with no existing notes or analyses
    When I sync Joplin with the running Workdash dashboard
    Then the repository has an empty notes notebook in Joplin
    When I add a note to the repository notes notebook and sync
    Then a coding agent can find the note in the repository notes directory

  @id:F-CLI-REPOSITORY-KNOWLEDGE-S003
  Scenario: Keep taking notes after the dashboard refreshes and restarts
    Given the dashboard shows a repository with no existing notes or analyses
    When I sync Joplin with the running Workdash dashboard
    And a dashboard refresh replaces that repository with another
    And I sync Joplin with the running Workdash dashboard
    Then both repositories have notes notebooks in Joplin
    When I restart Workdash with only the replacement repository on the dashboard
    And I sync Joplin with the running Workdash dashboard
    Then both repositories have notes notebooks in Joplin
    When I add a note to the original repository notes notebook and sync
    Then a coding agent can find the note in the repository notes directory

  @id:F-CLI-REPOSITORY-KNOWLEDGE-S004
  Scenario: Find the notes notebook for the project a todo targets
    Given the dashboard shows only a todo targeting a different repository with a mixed-case name
    When I sync Joplin with the running Workdash dashboard
    Then Joplin offers a notes notebook for the target but not the todo repository

  @id:F-CLI-REPOSITORY-KNOWLEDGE-S005
  Scenario: Read existing memory after restarting Workdash and saving the first note
    Given the dashboard shows a repository with memory but no notes or analyses
    When I sync Joplin with the running Workdash dashboard
    Then the repository memory is not yet visible in Joplin
    When I restart Workdash
    And I add a note to the repository notes notebook and sync
    Then I can read the original memory in the repository memory notebook

  @id:F-CLI-REPOSITORY-KNOWLEDGE-S006
  Scenario: Find one notes notebook for a GitHub issue and a todo targeting the same repository
    Given the dashboard shows a GitHub issue and a todo targeting the same repository with different capitalization
    When I sync Joplin with the running Workdash dashboard
    Then Joplin shows one repository notebook with a notes notebook
    When I add a note to the shared notes notebook and sync
    Then coding agents launched from the issue and the todo can both read the note
