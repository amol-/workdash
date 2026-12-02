from __future__ import annotations

import asyncio
import os
import re
import subprocess
from pathlib import Path

import pytest
from textual.widgets import DataTable, Static
from textual_diff_view import DiffView

import workdash.branchdiff as branchdiff
from workdash.workdash import main as workdash_main


def test_changed_files_include_committed_modified_and_untracked_files(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)

    (tmp_path / "committed.txt").write_text("base committed\n")
    (tmp_path / "modified.txt").write_text("base modified\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=tmp_path, check=True)

    subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=tmp_path, check=True)
    (tmp_path / "committed.txt").write_text("branch committed\n")
    subprocess.run(["git", "add", "committed.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "branch change"], cwd=tmp_path, check=True)

    (tmp_path / "modified.txt").write_text("working tree modified\n")
    (tmp_path / "untracked.txt").write_text("untracked\n")

    assert set(branchdiff.GitHelper().get_changed_files("main", tmp_path)) == {
        "committed.txt",
        "modified.txt",
        "untracked.txt",
    }


def test_default_diff_includes_commits_on_a_branch_tracking_its_pushed_head(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "Base", "--allow-empty"], cwd=tmp_path, check=True)
    # Model the local remote-tracking refs a fetch would leave behind.
    for args in (
        ["remote", "add", "origin", "https://github.com/owner/repo.git"],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
        ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        ["switch", "-qc", "feature"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    (tmp_path / "pushed.txt").write_text("already pushed\n")
    for args in (
        ["add", "pushed.txt"],
        ["commit", "-qm", "Feature work"],
        ["update-ref", "refs/remotes/origin/feature", "HEAD"],
        ["branch", "--set-upstream-to=origin/feature"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)

    git = branchdiff.GitHelper()
    assert git.get_base_branch(tmp_path) == "origin/main"
    assert git.get_changed_files(None, tmp_path) == ["pushed.txt"]


@pytest.mark.parametrize("target", [None, "main"])
def test_branchdiff_from_subdirectory_uses_repo_root_for_working_tree_files(
    tmp_path: Path,
    monkeypatch,
    target: str | None,
) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)

    nested_dir = tmp_path / "pkg" / "module"
    nested_dir.mkdir(parents=True)
    changed_file = nested_dir / "command.py"
    changed_file.write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=tmp_path, check=True)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=tmp_path, check=True)
    changed_file.write_text("base\nchanged\n", encoding="utf-8")

    captured: dict[str, object] = {}

    class FakeBranchDiffApp:
        def __init__(
            self,
            files: list[str],
            repo_path: Path,
            base_branch: str,
            git,
            github_client=None,
            **kwargs,
        ) -> None:
            captured["files"] = files
            captured["repo_path"] = repo_path
            captured["base_branch"] = base_branch
            captured["diff"] = git.get_file_diff(files[0], base_branch, repo_path)

        def run(self) -> None:
            captured["ran"] = True

    zellij_commands: list[list[str]] = []
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        if Path(command[0]).name == "zellij":
            zellij_commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")
        return real_run(command, *args, **kwargs)

    monkeypatch.chdir(nested_dir)
    monkeypatch.setattr(branchdiff, "BranchDiffApp", FakeBranchDiffApp)
    monkeypatch.setattr("workdash.launcher._resolve_zellij_binary", lambda: "/test/zellij")
    monkeypatch.setattr(subprocess, "run", run)

    assert workdash_main(["branchdiff", *([target] if target else [])]) == 0

    assert zellij_commands == []
    assert captured["files"] == ["pkg/module/command.py"]
    assert captured["repo_path"] == tmp_path
    assert captured["base_branch"] == "main"
    assert captured["diff"] == ("base\n", "base\nchanged\n")
    assert captured["ran"] is True


def test_branchdiff_rejects_non_git_directory(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))

    assert workdash_main(["branchdiff"]) != 0
    assert capsys.readouterr().err == "Error: Not a git repository.\n"


def test_branchdiff_reports_no_changes_instead_of_opening_viewer(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], check=True)
    subprocess.run(["git", "commit", "-qm", "Initial commit", "--allow-empty"], check=True)
    monkeypatch.setattr(branchdiff.BranchDiffApp, "run", lambda self: pytest.fail("Viewer opened"))

    assert workdash_main(["branchdiff"]) == 0
    assert capsys.readouterr() == ("No changes found.\n", "")


def test_branchdiff_footer_advertises_copy_selected_text() -> None:
    copy_binding = next(
        binding
        for binding in branchdiff.BranchDiffScreen.BINDINGS
        if getattr(binding, "action", None) == "screen.copy_text"
    )
    assert copy_binding.key == "ctrl+c"
    assert copy_binding.description == "Copy selected text"
    assert copy_binding.show is True


def test_branchdiff_app_preserves_existing_colorterm(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("COLORTERM", "24bit")
    branchdiff.BranchDiffApp([], tmp_path, "main")

    assert os.environ["COLORTERM"] == "24bit"


def test_branchdiff_groups_scroll_arrow_bindings_in_footer() -> None:
    bindings_by_action = {
        binding.action: binding
        for binding in branchdiff.BranchDiffScreen.BINDINGS
        if hasattr(binding, "action")
    }

    scroll_bindings = [
        bindings_by_action["scroll_diff_up"],
        bindings_by_action["scroll_diff_down"],
        bindings_by_action["scroll_diff_left"],
        bindings_by_action["scroll_diff_right"],
    ]

    assert [binding.key_display for binding in scroll_bindings] == ["↑", "↓", "←", "→"]
    assert {binding.description for binding in scroll_bindings} == {"Scroll diff"}
    assert {binding.group.description for binding in scroll_bindings} == {"Scroll diff"}
    assert {binding.group.compact for binding in scroll_bindings} == {True}


def test_branchdiff_file_list_keeps_horizontal_scroll_when_clicking_files(
    monkeypatch,
    tmp_path: Path,
) -> None:
    long_a = "src/workdash/very/long/path/that/needs/horizontal/scroll/a.py"
    long_b = "src/workdash/very/long/path/that/needs/horizontal/scroll/b.py"
    contents = {
        long_a: ("old a\n", "new a\n"),
        long_b: ("old b\n", "new b\n"),
    }

    def get_file_diff(filepath: str, base_branch: str, repo_path: Path) -> tuple[str, str]:
        return contents[filepath]

    monkeypatch.setattr(
        branchdiff.GitHelper, "get_file_diff", lambda self, *args: get_file_diff(*args)
    )
    app = branchdiff.BranchDiffApp([long_a, long_b], tmp_path, "main")

    async def run_smoke() -> None:
        async with app.run_test(size=(50, 20)) as pilot:
            await pilot.pause()
            table = app.screen.query_one("#file-list", DataTable)
            table.scroll_x = 12
            await pilot.pause()

            previous_scroll_x = table.scroll_x
            assert previous_scroll_x > 0

            await pilot.click("#file-list", offset=(2, 2))
            await pilot.pause()

            assert table.cursor_row == 1
            assert table.scroll_x == previous_scroll_x
            diff_view = app.screen.query_one("#diff-view", DiffView)
            assert diff_view.code_modified == "new b\n"

    asyncio.run(run_smoke())


def test_branchdiff_refresh_keeps_one_diff_view_when_selected_file_is_replaced(
    monkeypatch,
    tmp_path: Path,
) -> None:
    files = ["a.py", "b.py"]
    contents = {
        "a.py": ("old a\n", "new a\n"),
        "b.py": ("old b\n", "new b\n"),
    }

    def get_file_diff(filepath: str, base_branch: str, repo_path: Path) -> tuple[str, str]:
        return contents[filepath]

    monkeypatch.setattr(
        branchdiff.GitHelper, "get_file_diff", lambda self, *args: get_file_diff(*args)
    )
    monkeypatch.setattr(
        branchdiff.GitHelper, "get_changed_files", lambda self, base_branch, repo_path: files
    )
    app = branchdiff.BranchDiffApp(files, tmp_path, "main")

    async def run_smoke() -> None:
        async with app.run_test(size=(80, 20)) as pilot:
            await pilot.pause()
            await pilot.press("k")

            await pilot.press("r")

            diff_views = list(app.screen.query("#diff-view"))
            assert len(diff_views) == 1
            diff_view = app.screen.query_one("#diff-view", DiffView)
            assert diff_view.code_modified == "new b\n"

    asyncio.run(run_smoke())


def test_branchdiff_file_list_keeps_horizontal_scroll_when_switching_files(
    monkeypatch,
    tmp_path: Path,
) -> None:
    long_a = "src/workdash/very/long/path/that/needs/horizontal/scroll/a.py"
    long_b = "src/workdash/very/long/path/that/needs/horizontal/scroll/b.py"
    contents = {
        long_a: ("old a\n", "new a\n"),
        long_b: ("old b\n", "new b\n"),
    }

    def get_file_diff(filepath: str, base_branch: str, repo_path: Path) -> tuple[str, str]:
        return contents[filepath]

    monkeypatch.setattr(
        branchdiff.GitHelper, "get_file_diff", lambda self, *args: get_file_diff(*args)
    )
    app = branchdiff.BranchDiffApp([long_a, long_b], tmp_path, "main")

    async def run_smoke() -> None:
        async with app.run_test(size=(50, 20)) as pilot:
            await pilot.pause()
            table = app.screen.query_one("#file-list", DataTable)
            table.scroll_x = 12
            await pilot.pause()

            previous_scroll_x = table.scroll_x
            assert previous_scroll_x > 0

            await pilot.press("k")

            assert table.cursor_row == 1
            assert table.scroll_x == previous_scroll_x

    asyncio.run(run_smoke())


def test_branchdiff_app_scrolls_vertically_and_refreshes(monkeypatch, tmp_path: Path) -> None:
    long_old = "".join(f"old a {index}\n" for index in range(100))
    long_new = "".join(f"new a {index}\n" for index in range(100))
    contents = {
        "a.py": (long_old, long_new),
        "b.py": ("old b\n", "new b\n"),
    }

    def get_file_diff(filepath: str, base_branch: str, repo_path: Path) -> tuple[str, str]:
        return contents[filepath]

    changed_files = ["a.py", "b.py"]
    monkeypatch.setattr(
        branchdiff.GitHelper, "get_file_diff", lambda self, *args: get_file_diff(*args)
    )
    monkeypatch.setattr(
        branchdiff.GitHelper,
        "get_changed_files",
        lambda self, base_branch, repo_path: list(changed_files),
    )
    monkeypatch.delenv("COLORTERM", raising=False)
    app = branchdiff.BranchDiffApp(["a.py", "b.py"], tmp_path, "main")

    assert os.environ["COLORTERM"] == "truecolor"

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            table = app.screen.query_one("#file-list", DataTable)
            diff_view = app.screen.query_one("#diff-view", DiffView)

            assert table.cursor_row == 0
            assert diff_view.code_modified == long_new
            assert diff_view.annotations is True
            assert str(diff_view.line_styles["+"]) == "rgb(255,255,255) on rgb(20,63,36)"
            assert str(diff_view.line_styles["-"]) == "rgb(255,255,255) on rgb(104,0,0)"

            await pilot.press("down")

            assert table.cursor_row == 0
            assert diff_view.scroll_y > 0

            await pilot.press("up")

            assert table.cursor_row == 0
            assert diff_view.scroll_y == 0

            await pilot.press("space")

            assert table.cursor_row == 0
            assert diff_view.scroll_y > 1

            contents["a.py"] = (long_old, "refreshed a\n")
            await pilot.press("r")

            assert table.cursor_row == 0
            diff_view = app.screen.query_one("#diff-view", DiffView)
            assert diff_view.code_modified == "refreshed a\n"

            await pilot.press("k")
            changed_files.clear()
            await pilot.press("r")
            await pilot.press("down")
            await pilot.press("space")
            await pilot.press("up")

            assert app.is_running is True

            await pilot.press("q")

            assert app.is_running is False
            assert app.return_code == 0

    asyncio.run(run_smoke())


def test_branchdiff_erases_the_display_when_the_pane_is_resized(
    monkeypatch,
    tmp_path: Path,
) -> None:
    def get_file_diff(filepath: str, base_branch: str, repo_path: Path) -> tuple[str, str]:
        return ("old\n", "new\n")

    monkeypatch.setattr(
        branchdiff.GitHelper, "get_file_diff", lambda self, *args: get_file_diff(*args)
    )
    app = branchdiff.BranchDiffApp(["a.py", "b.py"], tmp_path, "main")

    async def run_smoke() -> None:
        async with app.run_test(size=(80, 20)) as pilot:
            await pilot.pause()
            written: list[str] = []
            monkeypatch.setattr(app._driver, "write", written.append)

            await pilot.resize_terminal(120, 40)
            await pilot.pause()

            assert "\x1b[2J" in written

    asyncio.run(run_smoke())


def test_branchdiff_header_renders_branch_and_pr_context_and_refreshes(
    monkeypatch, tmp_path: Path, fake_branch_gh
) -> None:
    import json

    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "Initial", "--allow-empty"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"],
        cwd=tmp_path,
        check=True,
    )
    main_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", main_sha], cwd=tmp_path, check=True
    )
    subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(["git", "switch", "-qc", "feature"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "Feature", "--allow-empty"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/feature", main_sha], cwd=tmp_path, check=True
    )
    subprocess.run(
        ["git", "branch", "--set-upstream-to=origin/feature", "feature"], cwd=tmp_path, check=True
    )

    real_run = subprocess.run

    def fake_run(command, *args, **kwargs):
        if command[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 7,
                "title": "Update renderer",
                "url": "https://github.com/owner/repo/pull/7",
                "state": "OPEN",
                "isDraft": True,
            }
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        if command[:3] == ["gh", "api", "graphql"]:
            payload = {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "commits": {
                                "nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]
                            },
                            "reviewDecision": "APPROVED",
                            "reviewRequests": {"totalCount": 0},
                            "closingIssuesReferences": {"nodes": []},
                        }
                    }
                }
            }
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        branchdiff.GitHelper, "get_file_diff", lambda self, *args: ("old\n", "new\n")
    )
    monkeypatch.setattr(
        branchdiff.GitHelper, "get_changed_files", lambda self, base, repo: ["a.py"]
    )
    app = branchdiff.BranchDiffApp(["a.py"], tmp_path, "origin/main")

    async def run_smoke() -> None:
        async with app.run_test(size=(100, 20)) as pilot:
            await pilot.pause()
            await app.screen._context_worker.wait()
            await pilot.pause()
            header = app.screen.query_one("#branch-header", Static)
            content = str(header.render())
            assert "branch: feature" in content
            assert "origin/feature (+1/-0)" in content
            assert "PR #7 [DRAFT] OPEN" in content
            assert "https://github.com/owner/repo/pull/7" in content

            await pilot.press("r")
            await pilot.pause()
            assert "PR #7" in str(header.render())

    asyncio.run(run_smoke())


def test_branchdiff_header_degrades_gracefully_outside_a_git_repo(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        branchdiff.GitHelper, "get_file_diff", lambda self, *args: ("old\n", "new\n")
    )
    app = branchdiff.BranchDiffApp(["a.py"], tmp_path, "main")

    async def run_smoke() -> None:
        async with app.run_test(size=(100, 20)) as pilot:
            await pilot.pause()
            await app.screen._context_worker.wait()
            await pilot.pause()
            content = str(app.screen.query_one("#branch-header", Static).render())
            assert "branch: unknown" in content
            assert "PR: unknown" in content

    asyncio.run(run_smoke())


def _make_feature_repo_with_origin(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "Initial", "--allow-empty"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(["git", "switch", "-qc", "feature"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "Feature", "--allow-empty"], cwd=tmp_path, check=True)


def _fake_gh_pr(monkeypatch, pr_payload, graphql_error=None):
    import json

    real_run = subprocess.run

    def fake_run(command, *args, **kwargs):
        if command[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(pr_payload), stderr="")
        if command[:3] == ["gh", "api", "graphql"]:
            if graphql_error is not None:
                raise subprocess.CalledProcessError(1, command, stderr=graphql_error)
            payload = {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "commits": {
                                "nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]
                            },
                            "reviewDecision": "APPROVED",
                            "reviewRequests": {"totalCount": 0},
                            "closingIssuesReferences": {"nodes": []},
                        }
                    }
                }
            }
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)


def _header_app(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(
        branchdiff.GitHelper, "get_file_diff", lambda self, *args: ("old\n", "new\n")
    )
    monkeypatch.setattr(
        branchdiff.GitHelper, "get_changed_files", lambda self, base, repo: ["a.py"]
    )
    return branchdiff.BranchDiffApp(["a.py"], tmp_path, "main")


def test_branchdiff_header_is_capped_at_two_lines_for_a_long_pr_title(
    monkeypatch, tmp_path: Path, fake_branch_gh
) -> None:
    _make_feature_repo_with_origin(tmp_path)
    _fake_gh_pr(
        monkeypatch,
        {
            "number": 7,
            "title": "A very long pull request title " * 5,
            "url": "https://github.com/owner/repo/pull/7",
            "state": "OPEN",
            "isDraft": False,
        },
    )
    app = _header_app(monkeypatch, tmp_path)

    async def run_smoke() -> None:
        async with app.run_test(size=(80, 20)) as pilot:
            await pilot.pause()
            await app.screen._context_worker.wait()
            await pilot.pause()
            header = app.screen.query_one("#branch-header", Static)
            assert header.outer_size.height <= 2
            content = str(header.render())
            assert "PR #7 OPEN" in content
            assert "…" in content
            assert "https://" not in content
            pr_row = app.screen._compositor.render_strips()[1].render(app.console)
            assert re.search(
                r"\x1b\]8;[^;]*;https://github\.com/owner/repo/pull/7\x1b\\(?:\x1b\[[0-9;]*m)*PR #7",
                pr_row,
            ), repr(pr_row)

    asyncio.run(run_smoke())


def test_branchdiff_header_keeps_pr_facts_when_the_ci_lookup_fails(
    monkeypatch, tmp_path: Path, fake_branch_gh
) -> None:
    _make_feature_repo_with_origin(tmp_path)
    _fake_gh_pr(
        monkeypatch,
        {
            "number": 7,
            "title": "Update renderer",
            "url": "https://github.com/owner/repo/pull/7",
            "state": "OPEN",
            "isDraft": False,
        },
        graphql_error="boom ci",
    )
    app = _header_app(monkeypatch, tmp_path)

    async def run_smoke() -> None:
        async with app.run_test(size=(100, 20)) as pilot:
            await pilot.pause()
            await app.screen._context_worker.wait()
            await pilot.pause()
            content = str(app.screen.query_one("#branch-header", Static).render())
            assert "PR #7 OPEN" in content
            assert "Update renderer" in content
            assert "https://github.com/owner/repo/pull/7" in content
            # The CI failure is noted on the PR line, truncated to the width.
            assert "(Failed to fetch CI status" in content

    asyncio.run(run_smoke())


def test_branchdiff_refresh_cancels_a_slow_initial_context_load(
    monkeypatch, tmp_path: Path
) -> None:
    from workdash.branchinfo import BranchContext
    from workdash.github_client import BranchPullRequestFacts

    def context(title: str) -> BranchContext:
        return BranchContext(
            repo="owner/repo",
            branch="feature",
            head_sha="0123456789abcdef",
            upstream=None,
            ahead=None,
            behind=None,
            pull_request=BranchPullRequestFacts(
                number=7,
                title=title,
                url="https://github.com/owner/repo/pull/7",
                state="OPEN",
                is_draft=False,
            ),
            ci_state=None,
            review_decision=None,
            review_requested=False,
            error=None,
        )

    calls = 0

    initial_started = asyncio.Event()
    initial_cancelled = asyncio.Event()

    async def fake_collect(self):
        nonlocal calls
        calls += 1
        if calls == 1:
            initial_started.set()
            try:
                await asyncio.sleep(10)
            finally:
                initial_cancelled.set()
            return context("STALE")
        return context("FRESH")

    monkeypatch.setattr(branchdiff.BranchDiffScreen, "_collect_context", fake_collect)
    monkeypatch.setattr(
        branchdiff.GitHelper, "get_file_diff", lambda self, *args: ("old\n", "new\n")
    )
    monkeypatch.setattr(
        branchdiff.GitHelper, "get_changed_files", lambda self, base, repo: ["a.py"]
    )
    app = branchdiff.BranchDiffApp(["a.py"], tmp_path, "main")

    async def run_smoke() -> None:
        async with app.run_test(size=(100, 20)) as pilot:
            await asyncio.wait_for(initial_started.wait(), 1)
            await pilot.press("r")
            await asyncio.wait_for(initial_cancelled.wait(), 1)
            await app.screen._context_worker.wait()
            await pilot.pause()
            header = app.screen.query_one("#branch-header", Static)
            assert "FRESH" in str(header.render())
            assert "STALE" not in str(header.render())

    asyncio.run(run_smoke())


@pytest.mark.parametrize("refreshes", [0, 2], ids=["initial", "overlapping-refreshes"])
def test_branchdiff_quit_waits_for_cancelled_lookup_cleanup(monkeypatch, tmp_path, refreshes):
    async def run_smoke() -> None:
        started = asyncio.Queue()
        cleanup_started = [asyncio.Event() for _ in range(refreshes + 1)]
        finish_cleanup = asyncio.Event()
        cleaned_up = set()
        launch_count = 0

        async def collect_context(*args, **kwargs):
            nonlocal launch_count
            launch = launch_count
            launch_count += 1
            started.put_nowait(launch)
            try:
                await asyncio.Future()
            finally:
                # Cancelling a lookup mid-launch must let it acquire and stop the process.
                cleanup_started[launch].set()
                await finish_cleanup.wait()
                cleaned_up.add(launch)

        monkeypatch.setattr(branchdiff, "collect_branch_context", collect_context)
        monkeypatch.setattr(branchdiff.GitHelper, "get_changed_files", lambda *args: [])
        app = branchdiff.BranchDiffApp([], tmp_path, "main")
        exit_app = app.exit
        cleanup_at_exit = []

        def exit_with_cleanup_recorded():
            cleanup_at_exit.append(cleaned_up.copy())
            exit_app()

        monkeypatch.setattr(app, "exit", exit_with_cleanup_recorded)
        async with app.run_test() as pilot:
            assert await asyncio.wait_for(started.get(), 1) == 0
            for launch in range(refreshes):
                await pilot.press("r")
                await asyncio.wait_for(cleanup_started[launch].wait(), 1)
                assert await asyncio.wait_for(started.get(), 1) == launch + 1

            quit_key = asyncio.create_task(pilot.press("q"))
            try:
                await asyncio.wait_for(cleanup_started[-1].wait(), 1)
            finally:
                finish_cleanup.set()
                await asyncio.wait_for(quit_key, 1)
            assert cleanup_at_exit == [set(range(refreshes + 1))]

    asyncio.run(run_smoke())


def test_branchdiff_header_labels_the_sha_as_head_and_detached_only_when_detached(
    monkeypatch, tmp_path: Path, fake_branch_gh
) -> None:
    _make_feature_repo_with_origin(tmp_path)
    subprocess.run(["git", "checkout", "-q", "--detach", "HEAD"], cwd=tmp_path, check=True)
    real_run = subprocess.run

    def fake_run(command, *args, **kwargs):
        if command[0] == "gh":
            pytest.fail("gh must not be called when no branch is checked out")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    app = _header_app(monkeypatch, tmp_path)

    async def run_smoke() -> None:
        async with app.run_test(size=(100, 20)) as pilot:
            await pilot.pause()
            await app.screen._context_worker.wait()
            await pilot.pause()
            content = str(app.screen.query_one("#branch-header", Static).render())
            assert "branch: detached HEAD" in content
            assert "HEAD:" in content
            assert "PR: unknown" in content
            assert "PR: none" not in content

    asyncio.run(run_smoke())


def test_get_ahead_behind_converts_malformed_output_into_a_runtime_error(
    monkeypatch, tmp_path: Path
) -> None:
    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout="not-a-count\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Failed to count commits against main"):
        branchdiff.GitHelper().get_ahead_behind("main", tmp_path)


def test_branchdiff_uses_one_replaceable_git_for_initial_display_and_refresh(monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    git = MagicMock()
    git.get_repo_root.return_value = tmp_path
    git.get_base_branch.return_value = "main"
    git.get_changed_files.return_value = ["a.py"]
    git.get_file_diff.side_effect = [("old\n", "first\n"), ("old\n", "refreshed\n")]
    factory = MagicMock(return_value=git)
    monkeypatch.setattr(branchdiff, "GitHelper", factory)
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected subprocess")
    )

    class NoGitHub:
        async def branch_pull_request(self, repo, branch):
            raise RuntimeError("no GitHub lookup in this test")

    monkeypatch.setattr(branchdiff, "GitHubClient", NoGitHub)

    def run(app):
        async def exercise():
            async with app.run_test() as pilot:
                await pilot.pause()
                assert app.screen.query_one("#diff-view", DiffView).code_modified == "first\n"
                await pilot.press("r")
                assert app.screen.query_one("#diff-view", DiffView).code_modified == "refreshed\n"

        asyncio.run(exercise())

    monkeypatch.setattr(branchdiff.BranchDiffApp, "run", run)
    assert branchdiff.run_branchdiff() == 0
    assert factory.call_count == 1
    assert git.get_changed_files.call_count == 2
    assert git.get_file_diff.call_count == 2
