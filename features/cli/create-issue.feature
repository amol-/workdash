@feature:F-CREATE
Feature: Create issues and sub-issues

  `workdash create` creates a GitHub issue through the running Workdash
  server: a root issue with the explicit parent `none`, or a native GitHub
  sub-issue of the given parent issue.

  Rules:
    - The first argument is the required parent: `owner/repo#NUMBER` or `none`.
    - `--repo`, `--title`, and `--body-file` are always required.
    - `--body-file -` reads the Markdown body from standard input.
    - The body file is read on the machine running the CLI; the server only
      receives the body text and performs the GitHub writes.
    - A parent link is hierarchy only: it never creates `blocked by`
      dependencies between siblings.

  @id:F-CREATE-S001
  Scenario: The parent argument is required
    When the user runs `workdash create --repo owner/repo --title "Root task" --body-file plan.md`
    Then the command is rejected before contacting the server

  @id:F-CREATE-S002
  Scenario: The destination repository is required for every create
    When the user runs `workdash create owner/repo#23 --title "Child task" --body-file task.md`
    Then the command is rejected before contacting the server

  @id:F-CREATE-S003
  Scenario: `none` creates a root issue in the required repository
    Given a server-backed Workdash session is ready to answer
    And the user has a body file `plan.md` with multiline Markdown content
    When the user runs `workdash create none --repo owner/repo --title "Root task" --body-file plan.md`
    Then the server creates issue #11 in `owner/repo` titled "Root task" with no parent
    And the command reports the new item ID and issue URL
    And the issue body preserves the Markdown content exactly

  @id:F-CREATE-S004
  Scenario: A child is created in the given repository even when the parent lives elsewhere
    Given a server-backed Workdash session is ready to answer
    And GitHub issue `owner/repo#23` exists
    And the user has a body file `task.md` with multiline Markdown content
    When the user runs `workdash create owner/repo#23 --repo other/lib --title "Child task" --body-file task.md`
    Then the server creates issue #7 in `other/lib` titled "Child task"
    And GitHub links `other/lib#7` as a native sub-issue of `owner/repo#23`
    And the command reports parent `owner/repo#23`

  @id:F-CREATE-S005
  Scenario: A pull request cannot be a parent
    Given a server-backed Workdash session is ready to answer
    And GitHub pull request `owner/repo#51` exists
    And the user has a body file `task.md` with multiline Markdown content
    When the user runs `workdash create owner/repo#51 --repo owner/repo --title "Child task" --body-file task.md`
    Then the command reports that the parent is not an issue
    And no issue is created on GitHub

  @id:F-CREATE-S006
  Scenario: A missing parent issue is rejected without creating an issue
    Given a server-backed Workdash session is ready to answer
    And the user has a body file `task.md` with multiline Markdown content
    When the user runs `workdash create owner/repo#999 --repo owner/repo --title "Child task" --body-file task.md`
    Then the command reports that the parent does not exist
    And no issue is created on GitHub

  @id:F-CREATE-S007
  Scenario: The title must be non-blank
    Given a server-backed Workdash session is ready to answer
    And the user has a body file `task.md` with multiline Markdown content
    When the user runs `workdash create none --repo owner/repo --title "   " --body-file task.md`
    Then the command is rejected and no issue is created on GitHub

  @id:F-CREATE-S008
  Scenario: The body must be non-blank
    Given a server-backed Workdash session is ready to answer
    And the user has a whitespace-only body file `empty.md`
    When the user runs `workdash create none --repo owner/repo --title "Root task" --body-file empty.md`
    Then the command is rejected and no issue is created on GitHub

  @id:F-CREATE-S009
  Scenario: The body can be read from standard input
    Given a server-backed Workdash session is ready to answer
    And the user pipes Markdown content to standard input
    When the user runs `workdash create none --repo owner/repo --title "Root task" --body-file -` reading standard input
    Then the server creates issue #11 in `owner/repo` titled "Root task" with no parent
    And the issue body is the piped Markdown content exactly

  @id:F-CREATE-S010
  Scenario: `--host` talks to a remote Workdash server without local GitHub access
    Given a server-backed Workdash session is ready to answer
    And the user has a body file `plan.md` with multiline Markdown content
    When the user runs `workdash create none --repo owner/repo --title "Root task" --body-file plan.md --host dashboard.lan`
    Then the command contacts the server at `dashboard.lan`
    And the CLI issues no local `gh` command

  @id:F-CREATE-S011
  Scenario: An unreachable server fails without a GitHub fallback
    Given no Workdash server is running
    And the user has a body file `plan.md` with multiline Markdown content
    When the user runs `workdash create none --repo owner/repo --title "Root task" --body-file plan.md`
    Then the command reports that `workdash` must be running

  @id:F-CREATE-S012
  Scenario: Creating in the todo repository keeps the todo conventions
    Given a server-backed Workdash session is ready to answer
    And GitHub issue `owner/repo#23` exists
    And the user has a body file `task.md` with multiline Markdown content
    When the user runs `workdash create owner/repo#23 --repo todo --title "Todo child" --body-file task.md`
    Then the server creates the issue in the configured todo repository `testuser/todos`
    And the todo issue is labeled `workdash-todo` and self-assigned
    And GitHub links it as a sub-issue of `owner/repo#23`

  @id:F-CREATE-S013
  Scenario: Two children of one parent get no automatic blockers
    Given a server-backed Workdash session is ready to answer
    And GitHub issue `owner/repo#23` exists
    And the user has a body file `task.md` with multiline Markdown content
    When the user creates `owner/repo#11` and `owner/repo#12` as children of `owner/repo#23`
    Then both are native sub-issues of `owner/repo#23`
    And GitHub records no blocker between `owner/repo#11` and `owner/repo#12`

  @id:F-CREATE-S014
  Scenario: JSON output reports the created issue
    Given a server-backed Workdash session is ready to answer
    And the user has a body file `plan.md` with multiline Markdown content
    When the user runs `workdash create none --repo owner/repo --title "Root task" --body-file plan.md --json`
    Then the command prints the created issue as JSON with id, repo, number, title, url, and parent
