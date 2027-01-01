@feature:F-CLI-AUTODISPATCH
Feature: Run and monitor autodispatch from the command line

  @id:F-AUTODISPATCH-S001
  Scenario: An autodispatch session continues until no work is ready
    Given an autodispatch server with two ready issues
    When the user runs `workdash autodispatch owner/repo --group project`
    Then `workdash info` shows the first issue developing in group `project`
    When the first agent pane exits
    Then `workdash info` shows the first issue being reviewed
    When the review completes
    Then `workdash info` shows the second issue developing in group `project`
    When the second agent pane exits
    Then `workdash info` shows the session has finished

  @id:F-AUTODISPATCH-S002
  Scenario: Independent sessions can be monitored and stopped
    Given an autodispatch server with two independent running sessions
    When the user runs `workdash info` to inspect autodispatch sessions
    Then both sessions show their group, scope and current task
    When the user runs `workdash autodispatch-stop` with one session's ID
    Then its agent pane remains open and the other session continues

  @id:F-AUTODISPATCH-S014
  Scenario: A failed session remains visible until restarted
    Given an autodispatch session has failed
    When the user runs `workdash info` to inspect autodispatch sessions
    Then the failed session and its error are visible
    When the user resolves the failure and runs `workdash autodispatch` for the same scope
    Then `workdash info` shows the replacement instead of the failure

  @id:F-AUTODISPATCH-S058
  Scenario: Inspect why an idle coding session is blocked
    Given an autodispatch agent remains idle without a linked pull request
    When the user runs `workdash info` to inspect autodispatch sessions
    Then the blocked session explains the missing link and advises against changing an existing pull request's base

  @id:F-AUTODISPATCH-S015
  Scenario: Starting an exact issue takes over from its running coding agent
    Given a coding agent is already working on ready issue `owner/repo#ISSUE-1`
    When the user runs `workdash autodispatch owner/repo#ISSUE-1`
    Then the existing coding pane closes and autodispatch takes over the issue

  @id:F-AUTODISPATCH-S018
  Scenario: Replace a running session to use a different group
    Given an autodispatch session is running for `owner/repo`
    When the user runs `workdash autodispatch owner/repo --group project` again
    Then `workdash info` shows only the replacement session in group `project`

  @id:F-AUTODISPATCH-S026
  Scenario: Opt into merging completed work once its reviewer approves
    Given ready work in `owner/repo` whose pull request will need a re-review
    When the user runs `workdash autodispatch owner/repo --automerge`
    And the completed pull request has been reviewed by Workdash
    Then the session waits without merging or dispatching again
    When the reviewer approves the pull request
    Then the pull request is merged

  @id:F-AUTODISPATCH-S027
  Scenario: Autodispatch briefs the agent to decompose the issue into sub-issues
    Given an autodispatch server with one ready issue
    When the user runs `workdash autodispatch owner/repo`
    Then the launched agent is briefed to decompose the dispatched issue into GitHub sub-issues via `workdash create` with the exact command prefilled for it
    And the briefing explains how to keep reused work in scope or hand it off explicitly

  @id:F-AUTODISPATCH-S035
  Scenario: Resume a clean pull request at review and merge when it passes
    Given issue `owner/repo#ISSUE-1` has a clean pull request awaiting review
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then `workdash info` shows the issue being reviewed without launching a coding agent
    When the review passes
    Then GitHub shows that pull request as merged

  @id:F-AUTODISPATCH-S054
  Scenario: Resume the first pull request GitHub lists for an issue
    Given issue `owner/repo#ISSUE-1` has a clean pull request awaiting review
    And GitHub lists an older pull request with failing checks after it for the same issue
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then `workdash info` shows the issue being reviewed without launching a coding agent
    When the review passes
    Then GitHub shows that pull request as merged
    And the other pull request stays open

  @id:F-AUTODISPATCH-S036
  Scenario: Resume an approved pull request with automerge
    Given issue `owner/repo#ISSUE-1` has an approved pull request with passing checks
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then GitHub shows that pull request as merged
    And the work directory stays empty

  @id:F-AUTODISPATCH-S038
  Scenario: Repair failing checks on a pull request
    Given issue `owner/repo#ISSUE-1` has a pull request with failing checks
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge` and repair setup is slow
    Then the command reports the session has started without waiting for the repair agent to open
    And a coding agent is asked to fix the failing checks
    When another pull request is linked to the issue and the checks pass while the repair agent is still working
    Then the original pull request stays open without starting review
    When the repair agent exits
    And the Workdash review passes
    Then GitHub shows that pull request as merged
    And the newly linked pull request stays open

  @id:F-AUTODISPATCH-S037
  Scenario Outline: Publish a todo's local work before an approved pull request can merge
    Given a targeted todo has an approved pull request and <local work> in an existing coding pane
    When the user runs `workdash autodispatch testuser/todos#ISSUE-7 --automerge`
    Then a replacement coding agent opens the same checkout with local work intact and is asked to publish PR work and preserve unrelated edits
    When the agent publishes the local changes and exits
    Then GitHub shows that pull request as merged

    Examples:
      | local work           |
      | uncommitted changes  |
      | an unpublished commit |
      | changes on close      |

  @id:F-AUTODISPATCH-S039
  Scenario: Resume a rejected pull request and wait for the requested re-review
    Given issue `owner/repo#ISSUE-1` has a pull request with changes requested
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then a coding agent is asked to address the review feedback
    When the agent requests re-review and exits
    And the Workdash review passes
    Then the session waits without merging the pull request
    When the requested reviewer approves the pull request
    Then GitHub shows that pull request as merged

  @id:F-AUTODISPATCH-S041
  Scenario: Leave an approved pull request with a clean behind checkout to a human
    Given issue `owner/repo#ISSUE-1` has an approved pull request and its checkout is behind
    When the user runs `workdash autodispatch owner/repo#ISSUE-1`
    Then the session finishes without launching an agent or merging the pull request
    And the checkout stays at its original commit

  @id:F-AUTODISPATCH-S040
  Scenario: Leave an approved first pull request to a human without automerge
    Given issue `owner/repo#ISSUE-1` has an approved pull request with a clean checkout in an existing coding pane
    And GitHub lists an older pull request with failing checks after it for the same issue
    When the user runs `workdash autodispatch owner/repo#ISSUE-1`
    Then the session finishes without launching an agent or merging the pull request
    And the existing coding pane stays open

  @id:F-AUTODISPATCH-S042
  Scenario: Address review feedback that arrives while waiting to merge an approved pull request
    Given issue `owner/repo#ISSUE-1` has an approved pull request with pending checks
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then the pull request waits for its checks without merging
    When the user links an older pull request with failing checks to `owner/repo#1`
    And a reviewer requests changes
    Then a coding agent is asked to address the original pull request's review feedback

  @id:F-AUTODISPATCH-S043
  Scenario: Automatically resume the reconciled parent pull request after its new sub-issue closes
    Given a targeted todo has an approved pull request and uncommitted changes in an existing coding pane
    When the user runs `workdash autodispatch testuser/todos#ISSUE-7 --automerge`
    Then a replacement coding agent opens the same checkout with local work intact and is asked to publish PR work and preserve unrelated edits
    When the user adds a sub-issue and the reconciliation agent discards its changes and exits
    Then the sub-issue is dispatched before the pull request can merge
    When the user links an older pull request with failing checks to `testuser/todos#7`
    And the sub-issue is closed and its coding agent exits
    Then GitHub shows the original parent pull request as merged
    And the newly linked pull request stays open

  @id:F-AUTODISPATCH-S044
  Scenario: Publish local work added while checks are pending
    Given issue `owner/repo#ISSUE-1` has an approved pull request with pending checks and a clean checkout
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    And the user links an older pull request with failing checks to `owner/repo#1`
    And the user edits the original checkout before the checks pass
    Then the pull request stays open and a coding agent is asked to reconcile the changes without discarding unrelated edits

  @id:F-AUTODISPATCH-S045
  Scenario: Leave a pull request open when it no longer closes the issue
    Given issue `owner/repo#ISSUE-1` has an approved pull request with pending checks
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    And the user removes the closing link before the checks pass
    Then the pull request stays open
    And `workdash info` reports why the session could not merge it

  @id:F-AUTODISPATCH-S046
  Scenario: Leave an issue's pull request awaiting review to a human
    Given issue `owner/repo#ISSUE-1` has a pull request awaiting review
    When the user runs `workdash autodispatch owner/repo#ISSUE-1`
    Then the session finishes without launching an agent or merging the pull request

  @id:F-AUTODISPATCH-S047
  Scenario: Merge after repairing checks when GitHub still approves the pull request
    Given issue `owner/repo#ISSUE-1` has an approved pull request with failing checks and no checkout
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then a coding agent is asked to fix the failing checks
    When the failing checks pass on rerun and the repair agent exits
    Then GitHub shows that pull request as merged without another Workdash review

  @id:F-AUTODISPATCH-S048
  Scenario: Keep unrelated local work when it blocks automerge
    Given a targeted todo has an approved pull request and uncommitted changes in an existing coding pane
    When the user runs `workdash autodispatch testuser/todos#ISSUE-7 --automerge`
    Then a replacement coding agent opens the same checkout with local work intact and is asked to publish PR work and preserve unrelated edits
    When the agent exits leaving the unrelated changes in place
    Then the changes remain and `workdash info` reports unpublished work instead of merging

  @id:F-AUTODISPATCH-S050
  Scenario: Wait for a coding pane opened in a new checkout during CI
    Given issue `owner/repo#ISSUE-1` has an approved pull request with pending checks and no checkout
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then the pull request waits for its checks without merging
    When the user opens a coding pane with `workdash code owner/repo#PR-9` and the checks pass
    Then the pull request stays open while the new coding pane is active, even without edits
    When the coding pane exits without changes
    Then GitHub shows that pull request as merged

  @id:F-AUTODISPATCH-S051
  Scenario: Finish a sub-issue opened during CI before merging its parent's pull request
    Given issue `owner/repo#ISSUE-1` has an approved pull request with pending checks
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then the pull request waits for its checks without merging
    When the user adds a sub-issue and the checks pass
    Then the sub-issue is dispatched before the pull request can merge
    When the sub-issue is closed and its coding agent exits
    Then GitHub shows the original parent pull request as merged

  @id:F-AUTODISPATCH-S052
  Scenario: Review a repaired pull request when GitHub approval was withdrawn during repair
    Given issue `owner/repo#ISSUE-1` has an approved pull request with failing checks
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then a coding agent is asked to fix the failing checks
    When the reviewer withdraws approval while the repair agent is still working
    And the failing checks pass on rerun and the repair agent exits
    Then `workdash info` shows the pull request being reviewed instead of merging

  @id:F-AUTODISPATCH-S055
  Scenario: Resume repository pull requests through merge
    Given a repository contains an authored pull request awaiting review
    When the user starts repository autodispatch with `--automerge`
    Then the pull request is reviewed and merged when approved

  @id:F-AUTODISPATCH-S056
  Scenario: Leave repository pull requests awaiting review to a human
    Given a repository contains an authored pull request awaiting review and another needing fixes
    When the user runs `workdash autodispatch owner/repo` without automerge
    Then the pull request needing fixes is worked on
    And the pull request awaiting review is left open

  @id:F-AUTODISPATCH-S057
  Scenario: Continue to dependent work after a merged pull request closes its issue
    Given an approved pull request closes an issue blocking a dependent issue that becomes ready after closure
    When the user starts repository autodispatch with `--automerge`
    Then the pull request is merged but the dependent issue is not started while its blocker remains open before the wait times out
    When GitHub closes the merged pull request's issue
    Then `workdash info` shows the dependent issue developing

  @id:F-AUTODISPATCH-S060
  Scenario: Queue a start while another session works on a sub-issue
    Given another autodispatch session is working on `owner/repo#ISSUE-2`, a sub-issue of `owner/repo#ISSUE-1`
    When the user runs `workdash autodispatch owner/repo#ISSUE-1`
    Then `workdash info` shows the session queued behind `owner/repo#ISSUE-2`
    When the other session finishes work on `owner/repo#ISSUE-2`
    Then `workdash info` shows the session developing `owner/repo#ISSUE-1`

  @id:F-AUTODISPATCH-S061
  Scenario: Find out why a queued session gave up after 24 hours
    Given another autodispatch session is working on `owner/repo#ISSUE-2`, a sub-issue of `owner/repo#ISSUE-1`
    When the user runs `workdash autodispatch owner/repo#ISSUE-1`
    Then `workdash info` shows the session queued behind `owner/repo#ISSUE-2`
    When the session has waited 24 hours without the other session finishing
    Then `workdash info` reports that `owner/repo#ISSUE-1` gave up waiting behind `owner/repo#ISSUE-2`

  @id:F-AUTODISPATCH-S064
  Scenario: Queue a start while another session works on a sub-issue's blocker
    Given another autodispatch session is working on `owner/repo#ISSUE-77`, which blocks `owner/repo#ISSUE-2`, a sub-issue of `owner/repo#ISSUE-1`
    When the user runs `workdash autodispatch owner/repo#ISSUE-1`
    Then `workdash info` shows the session queued behind `owner/repo#ISSUE-77`

  @id:F-AUTODISPATCH-S065
  Scenario: Show the worked item while a session re-checks readiness
    Given an autodispatch session developing `owner/repo#ISSUE-1`
    When the agent pane exits and the next readiness check is slow
    Then `workdash info` shows the session still on `owner/repo#ISSUE-1` while checking

  @id:F-AUTODISPATCH-S066
  Scenario: Rethink the design after repeated review feedback and merge once approved
    Given issue `owner/repo#ISSUE-1` has a pull request with changes requested
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then a coding agent is asked to address the review feedback
    And the latest briefing names no review round
    When the agent requests re-review and exits
    And the Workdash review passes
    And a reviewer requests changes again
    Then the latest briefing says this is review round 2 and suggests considering a simpler approach
    When the agent requests re-review and exits
    And a reviewer requests changes again
    Then the review round 3 briefing directs the agent to strongly evaluate a simpler design before patching further symptoms
    And no review briefing names a review loop yet
    When the agent requests re-review and exits
    And a reviewer requests changes again
    Then the review briefing points out this is review loop 3 and to report only CRITICAL findings
    And the latest briefing says this is review round 4 and nothing more
    When the agent requests re-review and exits
    And a reviewer requests changes again
    Then the latest briefing says this is review round 5 and suggests considering a simpler approach
    When the agent requests re-review and exits
    And a reviewer requests changes again
    Then the review round 6 briefing directs the agent to strongly evaluate a simpler design before patching further symptoms
    When the agent requests re-review and exits
    Then the session waits without merging the pull request
    When the requested reviewer approves the pull request
    Then GitHub shows that pull request as merged

  @id:F-AUTODISPATCH-S067
  Scenario: Repo-scoped autodispatch takes over from a coding agent already on the target worktree
    Given a coding agent is already working on ready issue `owner/repo#ISSUE-1`
    When the user runs `workdash autodispatch owner/repo`
    Then the existing coding pane closes and a new supervised pane develops the issue

  @id:F-AUTODISPATCH-S068
  Scenario: Repo-scoped autodispatch leaves a manually launched coding agent running
    Given the user manually launched a coding agent on ready issue `owner/repo#ISSUE-1`
    When the user runs `workdash autodispatch owner/repo`
    Then the manual coding pane keeps running and the session finishes without a replacement

  @id:F-AUTODISPATCH-S069
  Scenario: Work an issue's open blockers before the issue itself
    Given an autodispatch server with issue `owner/repo#1` blocked by `owner/repo#2`, itself blocked by `owner/repo#3`
    When the user runs `workdash autodispatch owner/repo#ISSUE-1`
    Then `workdash info` shows the session working on `owner/repo#ISSUE-3`
    When the agent pane working on `owner/repo#ISSUE-3` exits and GitHub closes issue `owner/repo#3`
    Then `workdash info` shows the session working on `owner/repo#ISSUE-2`
    When the agent pane working on `owner/repo#ISSUE-2` exits and GitHub closes issue `owner/repo#2`
    Then `workdash info` shows the session working on `owner/repo#ISSUE-1`
    When the agent pane working on `owner/repo#ISSUE-1` exits and GitHub closes issue `owner/repo#1`
    Then `workdash info` shows the session finished with no work left

  @id:F-AUTODISPATCH-S070
  Scenario: Continue with the issue after merging a blocker's existing pull request
    Given an autodispatch server with issue `owner/repo#1` blocked by `owner/repo#2`
    And issue `owner/repo#2` has an approved pull request `owner/repo#9` with passing checks
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then GitHub shows that pull request as merged
    And `workdash info` shows the session working on `owner/repo#ISSUE-1`

  @id:F-AUTODISPATCH-S074
  Scenario: Continue with the parent issue after merging its last open sub-issue's pull request
    Given an autodispatch server with `owner/repo#2` as the only open sub-issue of `owner/repo#1`
    And issue `owner/repo#2` has an approved pull request `owner/repo#9` with passing checks
    When the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge`
    Then GitHub shows that pull request as merged
    And `workdash info` shows the session working on `owner/repo#ISSUE-1`
