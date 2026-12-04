@feature:F-BRANCHDIFF-VIEW
Feature: Review branch changes from the shell

  @id:F-BRANCHDIFF-S001
  Scenario: Review current changes against the default branch
    Given the default branch has the old renderer and my checkout has the new renderer
    When I run `workdash branchdiff`
    Then the viewer opens on the renderer file with the old and new lines side by side

  @id:F-BRANCHDIFF-S002
  Scenario: Review current changes against a release branch instead
    Given the default branch has the old renderer and my checkout has the new renderer
    And my work is based on the release branch, which has a different renderer
    And my release pull request #7 is passing CI and my newer main pull request #9 is failing CI
    When I run `workdash branchdiff release`
    Then the viewer compares the release renderer with my new renderer
    And the header shows pull request #7 with passing CI

  @id:F-BRANCHDIFF-S026
  Scenario: See the fork's pull request when comparing against the upstream repository
    Given my fork branch has an approved pull request with passing CI into the upstream repository's main branch
    When I run `workdash branchdiff upstream/main`
    Then the header shows my fork's pull request in the upstream repository with passing CI and approval

  @id:F-BRANCHDIFF-S014 @private_zellij_server
  Scenario: Use the whole Zellij pane to review changes and return to the tiled layout
    Given the default branch has the old renderer and my checkout has the new renderer
    And GitHub is slow to return pull request details
    When I run `workdash branchdiff` from my tiled Zellij shell and press q while the pull request details are still loading
    Then the diff viewer fills the pane while I review
    And I return promptly to my shell in its original tiled layout without waiting for GitHub

  @id:F-BRANCHDIFF-S015
  Scenario: See branch and pull request context from a regular shell using Workdash's installed GitHub CLI
    Given my checkout is on a feature branch with an upstream and an open draft pull request that is passing CI and approved, and Workdash installed my only GitHub CLI
    And my checkout uses `ssh://git@ssh.github.com:443/owner/repo.git` as its origin
    When I run `workdash branchdiff` outside Zellij
    Then the header above the diff shows my branch, the upstream with ahead and behind counts, and the head SHA
    And the header shows the pull request number, title, draft flag, CI and review status, and URL

  @id:F-BRANCHDIFF-S016
  Scenario: The header reports no open pull request for this checkout
    Given my checkout is on a branch with no upstream whose only pull request was merged
    And other forks have open pull requests from branches with the same name
    When I run `workdash branchdiff`
    Then the header above the diff shows my branch, the base branch, and the head SHA
    And the header reports that there is no pull request

  @id:F-BRANCHDIFF-S017
  Scenario: A failed GitHub lookup shows an explicit unknown state
    Given my checkout is on a branch whose GitHub pull request lookup fails
    When I run `workdash branchdiff`
    Then the header above the diff shows my branch and the head SHA
    And the header reports the pull request as unknown

  @id:F-BRANCHDIFF-S018
  Scenario: A failed CI lookup still shows the pull request with an unknown CI state
    Given my checkout is on a branch with an open pull request whose CI status lookup fails
    When I run `workdash branchdiff`
    Then the header above the diff shows the pull request number, title, state, and URL
    And the header shows "CI: unknown"

  @id:F-BRANCHDIFF-S019
  Scenario: A detached checkout reports the pull request as unknown
    Given my checkout is detached from any branch
    When I run `workdash branchdiff`
    Then the header above the diff shows a detached HEAD and the head SHA
    And the header reports the pull request as unknown instead of none

  @id:F-BRANCHDIFF-S020
  Scenario: Review changes in a checkout hosted outside GitHub
    Given my checkout is on a branch whose origin is hosted outside github.com
    When I run `workdash branchdiff`
    Then the header above the diff shows my branch and the head SHA
    And the header reports the pull request as unknown instead of none

  @id:F-BRANCHDIFF-S021
  Scenario: Review an open pull request after renaming the local branch
    Given my renamed local branch still tracks the branch with my open pull request on GitHub and has no local changes
    When I run `workdash branchdiff`
    Then the header shows my local branch name and the pull request for its upstream branch

  @id:F-BRANCHDIFF-S022
  Scenario: Refresh the diff after committing while GitHub is slow
    Given I am reviewing a branch diff with an open pull request
    When I commit another change in a second shell and press "r" while GitHub is slow
    Then the viewer shows the new diff, HEAD and tracking counts while the pull request is loading

  @id:F-BRANCHDIFF-S023
  Scenario: See the pull request for a feature branch that tracks the default branch
    Given my feature branch tracks origin/main and has its own open pull request on GitHub
    When I run `workdash branchdiff`
    Then the header shows the feature branch's pull request and the tracking counts against origin/main

  @id:F-BRANCHDIFF-S024
  Scenario: See when a pull request still needs review without a reviewer assigned
    Given my branch has an open pull request that requires review but has no open review requests
    When I run `workdash branchdiff`
    Then the header shows the pending review indicator

  @id:F-BRANCHDIFF-S025
  Scenario: Review follow-up edits without seeing the parent branch's pull request
    Given I started a follow-up branch that tracks a branch with an open pull request passing CI and edited the README
    When I run `workdash branchdiff`
    Then the header reports that there is no pull request

  @id:F-BRANCHDIFF-S027
  Scenario: Find a fork pull request when origin is the base repository
    Given my fork branch has an approved pull request with passing CI into the upstream repository's main branch
    And origin is the base repository and my branch tracks the fork
    When I run `workdash branchdiff`
    Then the header shows my fork's pull request in the upstream repository with passing CI and approval

  @id:F-BRANCHDIFF-S028
  Scenario: Find a pull request targeting a different base
    Given my branch has an open pull request targeting release instead of main
    When I run `workdash branchdiff`
    Then the header shows pull request #7 with passing CI
