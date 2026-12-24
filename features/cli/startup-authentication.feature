@feature:F-STARTUP-PREFLIGHT
Feature: Sign in to GitHub before opening the dashboard

  @id:F-STARTUP-PREFLIGHT-S003
  Scenario: Sign in to GitHub and reopen Workdash
    Given the system is running inside a Zellij session
    And the GitHub CLI is installed but not authenticated
    And the user has a tracked issue titled "Fix the issue"
    When the user runs `workdash`
    Then Workdash tells the user to sign in with `gh auth login`
    When the user signs in with `gh auth login`
    And the user runs `workdash` again
    Then the dashboard opens in the `dashboard` tab and shows "Fix the issue"

  @id:F-STARTUP-PREFLIGHT-S004
  Scenario: Open the dashboard using a one-command GitHub token
    Given the system is running inside a Zellij session
    And the GitHub CLI is not signed in, but the user has a GitHub token
    And the user has a tracked issue titled "Fix the issue"
    When the user supplies the token only for the `workdash` command
    Then the dashboard opens in the `dashboard` tab and shows "Fix the issue"
    When the user quits the dashboard and checks GitHub authentication in its replacement shell
    Then the replacement shell no longer uses the one-command token

  @id:F-STARTUP-PREFLIGHT-S005
  Scenario: Open the dashboard using a one-command GitHub CLI profile
    Given the system is running inside a Zellij session
    And the GitHub CLI is installed but not authenticated
    And the user has a tracked issue titled "Fix the issue"
    When the user selects an authenticated GitHub CLI profile and host only for `workdash`
    Then the dashboard opens in the `dashboard` tab and shows "Fix the issue"

  @id:F-STARTUP-PREFLIGHT-S006
  Scenario: Keep inherited GitHub authentication after using a one-command token
    Given the system is running inside a Zellij session
    And the session already has a GitHub token
    And the user has a tracked issue titled "Fix the issue"
    When the user supplies the token only for the `workdash` command
    Then the dashboard opens in the `dashboard` tab and shows "Fix the issue"
    When the user quits the dashboard and checks GitHub authentication in its replacement shell
    Then the replacement shell uses the session's original GitHub token
