@feature:F-WEBSITE-NEWS
Feature: Read Workdash news

  @id:F-WEBSITE-NEWS-S001
  Scenario: Find and read the latest news from the website
    Given the Workdash website has published news on multiple dates
    When a visitor opens News from the main navigation
    Then they see dated excerpts with the newest news first
    When they follow a post's link
    Then they can read the complete post

  @id:F-WEBSITE-NEWS-S002
  Scenario: Check that a generated post can be found from News
    Given the Workdash website has published news on multiple dates
    And a generated news post is missing its link on the News page
    When a contributor checks the website before submitting it
    Then the check fails and names the missing post link without changing the site

  @browser
  @id:F-WEBSITE-NEWS-S003
  Scenario: Read a news post with an image on a phone
    Given the Workdash website has published news on multiple dates
    When a visitor opens a news post with a wide image at 390 pixels
    Then they can see the full image without distortion or horizontal scrolling
