@feature:F-WEBSITE-NEWS
Feature: Read Workdash news

  @id:F-WEBSITE-NEWS-S001
  Scenario: Find and read the latest news from the website
    Given the Workdash website has published news on multiple dates
    When a visitor opens News from the main navigation
    Then they see dated excerpts with the newest news first
    When they follow a post's link
    Then they can read the complete post
