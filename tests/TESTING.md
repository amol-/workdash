# Testing

## Choose the test before writing it

**BDD is the executable user guide.** Ask: “Would we teach this journey in a
Workdash user guide?” Being user-visible is not enough. A scenario shows a
realistic way to accomplish a goal, recover from a problem, or experience an
automatic outcome that is part of the main workflow. The journey does not need
an explicit user action at every step.

- **TUI journeys** go in `features/tui/`. Use the keys and actions a person
  would actually use.
- **CLI journeys** go in `features/cli/`. Use the command a person would run and
  verify the outcome through its human-facing output. Test `--json` fields and
  formatting in plain tests, not in scenarios.
- **Internal HTTP API** coverage belongs in plain tests. A real user journey
  should not become an API scenario just because the TUI or CLI uses HTTP.
- **The website is not Workdash.** Never cover `site/` in BDD scenarios; it is
  repository content, not a product journey. Test it in plain tests under
  `tests/site/`.
- **Everything else** goes in plain tests under `tests/`: corner cases,
  internal rules, failure handling that requires no user action, and layout
  regressions. Use the smallest test that proves the behavior; use a TUI or
  end-to-end test only when a lower-level test cannot prove it.

Classify by what the test proves, not by the tool it uses. A plain test can
press real keys; a BDD step can use a helper to set up state without exposing
that helper in the scenario.

## Workdash examples

| BDD journey | Plain test |
| --- | --- |
| Press `r` to refresh the dashboard. | A failed refresh shows an error, dismisses the overlay, and keeps the old list. |
| Sign in with `gh auth login` and relaunch Workdash when prompted. | Different ways the authentication check can fail. |
| Start new work from an issue; continue existing work from an authored PR. These are distinct journeys even though both start with `d`. | Which linked issue wins when one PR closes several issues. |
| Focus a blocked agent's pane, type guidance, and see autodispatch resume. Automatic resumption is part of the journey. Stopping a blocked session is another journey. | Verify that `workdash write` sends input. Don't use it in the recovery scenario just because it is convenient for the test. |
| Find and open a work item. | Verify every row stays visible above the action bar while scrolling. |

## Write and maintain scenarios

- Name the user's goal. Use `Given` for relevant starting state, `When` for
  the action or event that moves the journey forward, and `Then` for an
  observable outcome. Leave out internal calls, data structures, and incidental
  setup. For recovery, show what the user does to get unstuck.
- Use the interface that teaches the action. How the user first noticed a
  blocked session is usually irrelevant to the recovery scenario. Give the TUI
  and CLI their own scenarios when both teach a real way to use Workdash.
- Keep feature descriptions brief. Don't put behavioral requirements in a
  prose `Rules:` list. Prove them in executable scenarios or plain tests.
- Check existing coverage before adding a test. Test each behavior once. Two
  tests can exercise the same feature if they prove different things; don't
  repeat a shared assertion just because there are two interfaces. When moving
  a corner case out of BDD, preserve its coverage in a plain test.
- Start with a `.feature` scenario when adding or changing a user journey.
  Don't create or update a scenario solely to document an internal change,
  a corner case, or a formatting regression.

## Keep integration tests fast

- **Run Workdash components together in one process.** Fake the external
  boundary, not the Workdash logic under test. For a dashboard menu choice,
  record the viewer launch and assert the resulting selection, status, or focus.
  A fake executable still starts a process; prefer an in-process substitute.
- **Match the fake to the test.** For routing and orchestration, return known
  facts from the fake Git or GitHub client. For command construction and
  parsing, keep the real adapter and supply stdout, stderr, and exit status at
  the command runner. Replace only the call you need, not the whole subprocess
  module: the real exception classes must still work.
- **Keep real processes where the process is part of the regression.** Use real
  Git repositories for checkout, upstream, or dirty-worktree behavior; real
  Zellij for shipped-plugin permissions, pane focus, shell exit, or session
  recovery; and real children for signals, inherited environment, or cleanup.
  Before converting a test, name the regression it catches and identify the
  live check that still covers the boundary. Add a focused live check first if
  none exists. Record the mapping in the PR, not in source comments.
- **Separate fast setup from live setup.** Don't start external tools in a
  shared fixture for tests that don't need them. Keep live fixtures isolated
  from the developer's Workdash session and verify their processes exit.
- **Wait for the result, not a delay.** When a fake can signal readiness, signal
  after publishing state and wait on an event or queue with a timeout. Release
  blocked work in `finally`, then join and assert the worker stopped. Keep
  bounded polling for external state with no notification, and real time when
  timing is the assertion. A timeout is a deadline, not time necessarily spent.

When optimizing an existing test, compare the same test IDs in three serial
runs before and after (`-n 0 --durations=0 --durations-min=0`). Compare median
elapsed time and count actual process launches, not calls written in source.
Keep assertions on observable results, including errors, ordering, and cleanup.

## Focused dashboard and viewer checks

Use the in-process checks when changing refreshes, the diff viewport, or view-menu
choices. The selected tests do not launch external tools themselves; pytest still
starts the test cleanup watcher.

```bash
PYTHONPATH=src pytest -n 0 \
  tests/test_tui.py::test_dashboard_reports_dispatch_outcomes_at_startup \
  tests/test_tui.py::test_autodispatch_highlights_linked_prs_when_issue_row_is_absent \
  tests/test_branchdiff.py::test_edit_in_later_separated_hunk_keeps_viewport \
  tests/bdd/test_features.py::test_open_the_selected_item_in_my_browser \
  tests/bdd/test_features.py::test_back_out_of_the_view_menu
```

Use the live checks when changing pane launch, focus, exit, or subprocess cleanup.
Put the pinned Zellij from `workdash.config.ZELLIJ_VERSION` on `PATH` and make
sure the test environment has `pip` for building and installing the wheel.

```bash
PYTHONPATH=src pytest -n 0 \
  tests/bdd/test_features.py::test_read_the_selected_item_without_leaving_the_dashboard_session \
  tests/bdd/test_features.py::test_read_the_github_page_with_a_terminal_browser \
  tests/test_conversational_agent.py::test_installed_distribution_plugin_moves_live_pane_in_real_zellij \
  tests/test_zellij_integration.py::test_launch_pane_and_wait_blocks_until_the_pane_command_exits_in_its_group_tab \
  tests/test_github_client.py::test_branch_lookup_reaps_gh_when_cancelled_before_receiving_its_handle
```

These are focused selections, not a partition of the suite. Run the default
suite for broader coverage; tests outside either selection may launch real tools.

## Textual UI tests

- Don't add `await pilot.pause()` immediately after `await pilot.press(...)`
  just to let the UI settle. Textual already waits for idle while processing
  each key. For separate asynchronous work, wait for the specific condition.
- When testing what a dashboard refresh displays, change the fake session
  state, drive the real panel refresh, and let the next frame render. Disable
  only the competing periodic refresh in that test. Keep focused checks that
  automatic refresh and timed notices still work on their own.
- Use widget cursor and scroll operations for navigation that only sets up the
  test. Assert the starting selection and visible rows. Keep real keypresses
  across the edge being tested, actual resize or edit actions, and assertions
  on rendered frames or file contents.
