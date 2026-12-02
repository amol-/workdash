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

  @id:F-WEBSITE-NEWS-S004
  Scenario Outline: Regenerate corrected news before submitting it
    Given the Workdash website has published news on multiple dates
    And a contributor corrects the <part> of a news source
    When a contributor checks the website before submitting it
    Then the check reports stale news without changing the site
    When the contributor regenerates the news pages
    Then the website passes the check and shows the correction

    Examples:
      | part              |
      | opening paragraph |
      | post body         |

  @id:F-WEBSITE-NEWS-S005
  Scenario: Use a dashboard image that will be published with the post
    Given the Workdash website has published news on multiple dates
    And a contributor points a post at a dashboard image in the news source folder
    When the contributor builds and checks the news
    Then both commands reject the reference to the unpublished image
    When the contributor points the post back at img/dashboard.gif
    Then both commands accept the reference

  @id:F-WEBSITE-NEWS-S006
  Scenario: Rebuild the website with an incompatible Mistral Vibe installed
    Given the Workdash website has published news on multiple dates
    And a contributor corrects the post body of a news source
    And an incompatible Mistral Vibe is on PATH
    When the contributor runs the full website build with the screenshot renderer installed
    Then the build reports that the Vibe capture is opt-in and keeps the existing Vibe GIF
    And the other screenshots are regenerated
    And the website passes the check and shows the correction

  @id:F-WEBSITE-NEWS-S007
  Scenario: Request only the Vibe capture without Mistral Vibe installed
    Given Mistral Vibe is not on PATH
    When a contributor requests only the vibe-session capture
    Then the command fails and tells them that Mistral Vibe is required on PATH
