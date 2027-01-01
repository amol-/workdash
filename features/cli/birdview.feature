@feature:F-CLI-BIRDVIEW
Feature: Share a snapshot of current work
  Share the running server's available work without opening the TUI.

  @id:F-CLI-BIRDVIEW-S001
  Scenario: Share current work from a remote server
    Given a Workdash server with ongoing work
    When the user requests a birdview from that server
    Then the snapshot shows the current work with issue titles, links, pane IDs and blocked status

  @id:F-CLI-BIRDVIEW-S002
  Scenario: Open the birdview web page
    Given a Workdash server with ongoing work
    When the user opens the birdview web page
    Then the page is served and loads the ongoing autodispatches and most recent items
