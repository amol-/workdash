from __future__ import annotations

import asyncio
import os
import re
import subprocess
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock

import pytest
from textual.widgets import DataTable, Static, TextArea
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


def test_branchdiff_shows_twelve_context_lines_around_each_change() -> None:
    old_lines = [f"line {index}\n" for index in range(40)]
    new_lines = list(old_lines)
    new_lines[20] = "changed\n"

    view = branchdiff.WorkdashDiffView("a.py", "a.py", "".join(old_lines), "".join(new_lines))
    groups = view.grouped_opcodes

    assert len(groups) == 1
    equal_before, (tag, a1, a2, b1, b2), equal_after = groups[0]
    assert equal_before[:3] == ("equal", 8, 20)  # 12 context lines before the change
    assert tag == "replace" and (a1, a2, b1, b2) == (20, 21, 20, 21)
    assert equal_after[:3] == ("equal", 21, 33)  # 12 context lines after the change


def test_branchdiff_merges_hunks_up_to_24_lines_apart_but_not_further() -> None:
    def diff_with_changes_at(first: int, second: int) -> branchdiff.WorkdashDiffView:
        old_lines = [f"line {index}\n" for index in range(60)]
        new_lines = list(old_lines)
        new_lines[first] = "first change\n"
        new_lines[second] = "second change\n"
        return branchdiff.WorkdashDiffView("a.py", "a.py", "".join(old_lines), "".join(new_lines))

    # 24 unchanged lines between the changes (indices 11..34) merge into one hunk.
    assert len(diff_with_changes_at(10, 35).grouped_opcodes) == 1
    # 25 unchanged lines between the changes (indices 11..35) stay two hunks.
    assert len(diff_with_changes_at(10, 36).grouped_opcodes) == 2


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
        bindings_by_action["previous_line"],
        bindings_by_action["next_line"],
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
            assert app.screen._selected_line == 2

            await pilot.press("up")

            assert table.cursor_row == 0
            assert app.screen._selected_line == 1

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


def test_page_of_removed_lines_cannot_delete_offscreen_working_tree_line(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path = tmp_path / "example.txt"
    path.write_text("kept\n" + "".join(f"removed {i}\n" for i in range(60)))
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    path.write_text("kept\n")

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main")
        async with app.run_test(size=(100, 25)) as pilot:
            await pilot.press("space")
            screen = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
            assert "removed 30" in screen and "▶" not in screen
            await pilot.press("d")
            assert path.read_text() == "kept\n"

    asyncio.run(run())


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
        if command[:5] == ["gh", "api", "-X", "GET", "repos/owner/repo/pulls"]:
            payload = {
                "number": 7,
                "title": "Update renderer",
                "html_url": "https://github.com/owner/repo/pull/7",
                "state": "open",
                "draft": True,
            }
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps([payload]), stderr="")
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
            await app.screen._context_worker.wait()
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
        async with app.run_test(size=(100, 20)):
            await app.screen._context_worker.wait()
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


def test_branchdiff_context_degrades_for_an_undecodable_branch_name(tmp_path: Path) -> None:
    _make_feature_repo_with_origin(tmp_path)
    subprocess.run(["git", "branch", "-m", b"feature-\xff"], cwd=tmp_path, check=True)

    context = branchdiff.BranchContext.read(tmp_path, "main", branchdiff.GitHelper())

    assert context.branch is None
    assert not context.loading
    assert context.error == "branch unknown"


@pytest.mark.parametrize(
    ("git_args", "expected_upstream", "expected_ahead"),
    [
        (["tag", "local-review"], "origin/feature", 0),
        (["update-ref", "-d", "refs/remotes/origin/feature"], None, 1),
    ],
    ids=["same-named-tag", "pruned-upstream"],
)
def test_branchdiff_context_separates_origin_lookup_from_upstream_display(
    tmp_path: Path, git_args: list[str], expected_upstream: str | None, expected_ahead: int
) -> None:
    from unittest.mock import AsyncMock, Mock, call

    _make_feature_repo_with_origin(tmp_path)
    for args in (
        ["update-ref", "refs/remotes/origin/feature", "HEAD"],
        ["branch", "--set-upstream-to=origin/feature"],
        ["branch", "-m", "local-review"],
        git_args,
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    github = Mock(open_branch_pull_request=AsyncMock(return_value=None))

    context = branchdiff.BranchContext.read(tmp_path, "main", branchdiff.GitHelper())
    asyncio.run(context.resolve_pull_request(github))

    assert context.upstream == expected_upstream
    assert (context.ahead, context.behind) == (expected_ahead, 0)
    assert github.open_branch_pull_request.await_args_list == [
        call("owner/repo", "local-review", base_branch="main", head_owner="owner"),
        call(
            "owner/repo",
            "feature",
            base_branch="main",
            head_owner="owner",
            expected_head_sha=context.head_sha,
        ),
        call("owner/repo", "local-review", base_branch=None, head_owner="owner"),
        call(
            "owner/repo",
            "feature",
            base_branch=None,
            head_owner="owner",
            expected_head_sha=context.head_sha,
        ),
    ]


def test_branchdiff_finds_fork_pr_when_tracking_ref_is_not_fetched(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock, Mock

    _make_feature_repo_with_origin(tmp_path)
    for args in (
        ["remote", "add", "fork", "https://github.com/contributor/repo.git"],
        ["config", "remote.fork.fetch", "+refs/heads/main:refs/remotes/fork/main"],
        ["config", "branch.feature.remote", "fork"],
        ["config", "branch.feature.merge", "refs/heads/feature"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    pr = Mock(number=7)
    github = Mock(
        open_branch_pull_request=AsyncMock(return_value=pr),
        branch_ci_and_closing_issues=AsyncMock(return_value=("SUCCESS", "APPROVED", False, [])),
    )

    context = branchdiff.BranchContext.read(tmp_path, "main", branchdiff.GitHelper())
    resolved = asyncio.run(context.resolve_pull_request(github))

    assert context.upstream is None
    assert context.loading
    assert resolved.pull_request is pr
    assert resolved.error is None
    github.open_branch_pull_request.assert_awaited_once_with(
        "owner/repo", "feature", base_branch="main", head_owner="contributor"
    )


@pytest.mark.parametrize("difference", ["github-head", "staged", "untracked"])
def test_branchdiff_does_not_inherit_upstream_pr_for_different_work(
    tmp_path: Path, monkeypatch, difference: str
) -> None:
    import json

    _make_feature_repo_with_origin(tmp_path)
    git = branchdiff.GitHelper()
    github_head = git.get_head_sha(tmp_path)
    for args in (
        ["update-ref", "refs/remotes/origin/feature", "HEAD"],
        ["switch", "-qc", "follow-up", "--track", "origin/feature"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    if difference == "github-head":
        # The local tracking ref still matches, but the PR has been force-pushed to another commit.
        github_head = subprocess.check_output(
            ["git", "rev-parse", "main"], cwd=tmp_path, text=True
        ).strip()
    else:
        (tmp_path / "README.md").write_text("Follow-up documentation\n")
        args = (
            ["add", "README.md"]
            if difference == "staged"
            else ["config", "status.showUntrackedFiles", "no"]
        )
        subprocess.run(["git", *args], cwd=tmp_path, check=True)

    async def lookup(command):
        assert command[4] == "repos/owner/repo/pulls", command
        if "head=owner:follow-up" in command:
            return "[]"
        assert "head=owner:feature" in command, command
        return json.dumps(
            [
                {
                    "number": 7,
                    "title": "Parent PR",
                    "html_url": "https://github.com/owner/repo/pull/7",
                    "draft": False,
                    "head": {"sha": github_head},
                }
            ]
        )

    monkeypatch.setattr("workdash.github_client._run_branch_lookup", lookup)
    context = branchdiff.BranchContext.read(tmp_path, "main", git)
    resolved = asyncio.run(context.resolve_pull_request(branchdiff.GitHubClient()))

    assert not resolved.loading
    assert resolved.error is None
    assert resolved.pull_request is None


def _fake_gh_pr(monkeypatch, pr_payload, graphql_error=None):
    import json

    real_run = subprocess.run

    def fake_run(command, *args, **kwargs):
        if command[:5] == ["gh", "api", "-X", "GET", "repos/owner/repo/pulls"]:
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps([pr_payload]), stderr=""
            )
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


def test_branchdiff_shows_initial_diff_while_local_header_git_is_slow(
    monkeypatch, tmp_path: Path
) -> None:
    _make_feature_repo_with_origin(tmp_path)
    subprocess.run(["git", "remote", "remove", "origin"], cwd=tmp_path, check=True)
    get_ahead_behind = branchdiff.GitHelper.get_ahead_behind

    async def run_smoke() -> None:
        loop = asyncio.get_running_loop()
        counting = asyncio.Event()
        finish_counting = Event()

        def slow_count(self, ref, repo_path):
            loop.call_soon_threadsafe(counting.set)
            assert finish_counting.wait(5), "Initial diff did not appear during commit counting"
            return get_ahead_behind(self, ref, repo_path)

        monkeypatch.setattr(branchdiff.GitHelper, "get_ahead_behind", slow_count)
        app = _header_app(monkeypatch, tmp_path)
        async with app.run_test():
            try:
                await asyncio.wait_for(counting.wait(), 1)
                table = app.screen.query_one("#file-list", DataTable)
                assert table.row_count == 1
                assert table.get_row_at(0) == ["a.py"]
                assert app.screen.query_one("#diff-view", DiffView).code_modified == "new\n"
            finally:
                finish_counting.set()
            await app.screen._context_worker.wait()
            header = app.screen.query_one("#branch-header", Static)
            assert "branch: feature  main (+1/-0)" in str(header.render())

    asyncio.run(run_smoke())


def test_branchdiff_header_keeps_sha_counts_and_ci_failure_visible_with_long_names(
    monkeypatch, tmp_path: Path, fake_branch_gh
) -> None:
    _make_feature_repo_with_origin(tmp_path)
    branch = "feature/keep-branch-and-pull-request-info-visible-in-branchdiff"
    subprocess.run(["git", "branch", "-m", branch], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "update-ref", f"refs/remotes/origin/{branch}", "main"], cwd=tmp_path, check=True
    )
    subprocess.run(
        ["git", "branch", f"--set-upstream-to=origin/{branch}"], cwd=tmp_path, check=True
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True)[:12]
    _fake_gh_pr(
        monkeypatch,
        {
            "number": 7,
            "title": "A very long pull request title " * 5,
            "html_url": "https://github.com/owner/repo/pull/7",
            "state": "open",
            "draft": False,
        },
        graphql_error="boom ci",
    )
    app = _header_app(monkeypatch, tmp_path)

    async def run_smoke() -> None:
        async with app.run_test(size=(82, 20)) as pilot:
            await pilot.pause()
            await app.screen._context_worker.wait()
            await pilot.pause()
            rows = app.screen._compositor.render_strips()
            assert "branch: feature/" in rows[0].text
            assert "origin/feature/" in rows[0].text
            assert f"(+1/-0)  HEAD: {head}" in rows[0].text
            assert "PR #7 OPEN" in rows[1].text
            assert "CI: unknown" in rows[1].text
            assert "…" in rows[1].text
            assert "https://" not in rows[1].text
            assert "Changed Files" in rows[2].text
            pr_row = rows[1].render(app.console)
            assert re.search(
                r"\x1b\]8;[^;]*;https://github\.com/owner/repo/pull/7\x1b\\(?:\x1b\[[0-9;]*m)*PR #7",
                pr_row,
            ), repr(pr_row)

            await pilot.resize_terminal(240, 20)
            rows = app.screen._compositor.render_strips()
            assert f"origin/{branch} (+1/-0)  HEAD: {head}" in rows[0].text
            assert "https://github.com/owner/repo/pull/7" in rows[1].text

    asyncio.run(run_smoke())


def test_branchdiff_refresh_cancels_a_slow_initial_context_load(
    monkeypatch, tmp_path: Path
) -> None:
    import json

    from workdash import github_client

    _make_feature_repo_with_origin(tmp_path)
    initial_started = asyncio.Event()
    initial_cancelled = asyncio.Event()

    async def lookup(command):
        if command[2] == "graphql":
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "closingIssuesReferences": {"nodes": []},
                            }
                        }
                    }
                }
            )
        if not initial_started.is_set():
            initial_started.set()
            try:
                await asyncio.Future()
            finally:
                initial_cancelled.set()
        return json.dumps(
            [
                {
                    "number": 7,
                    "title": "Refreshed PR",
                    "html_url": "https://github.com/owner/repo/pull/7",
                    "draft": False,
                }
            ]
        )

    monkeypatch.setattr(github_client, "_run_branch_lookup", lookup)
    app = _header_app(monkeypatch, tmp_path)

    async def run_smoke() -> None:
        async with app.run_test(size=(100, 20)) as pilot:
            await asyncio.wait_for(initial_started.wait(), 1)
            header = app.screen.query_one("#branch-header", Static)
            assert "branch: feature" in str(header.render())
            assert "PR: loading" in str(header.render())
            await pilot.press("r")
            await asyncio.wait_for(initial_cancelled.wait(), 1)
            await app.screen._context_worker.wait()
            assert "Refreshed PR" in str(header.render())

    asyncio.run(run_smoke())


@pytest.mark.parametrize("refreshes", [0, 2], ids=["initial", "overlapping-refreshes"])
def test_branchdiff_quit_waits_for_cancelled_lookup_cleanup(monkeypatch, tmp_path, refreshes):
    from workdash import github_client

    _make_feature_repo_with_origin(tmp_path)

    async def run_smoke() -> None:
        started = asyncio.Queue()
        cleanup_started = [asyncio.Event() for _ in range(refreshes + 1)]
        finish_cleanup = asyncio.Event()
        cleaned_up = set()
        launch_count = 0

        async def lookup(command):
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

        monkeypatch.setattr(github_client, "_run_branch_lookup", lookup)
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
        async with app.run_test(size=(100, 20)):
            await app.screen._context_worker.wait()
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
    git.get_current_branch.return_value = "feature"
    git.get_head_sha.return_value = "0123456789abcdef"
    git.get_upstream.return_value = None
    git.get_ahead_behind.return_value = 1, 0
    git.remote_url.return_value = None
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


@pytest.mark.parametrize("line", [2, 4])
def test_insert_above_selected_line_with_context_and_deletion(tmp_path: Path, line: int) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path = tmp_path / "example.txt"
    path.write_text("context first\ndeleted\ncontext middle\nold change\ncontext last\n")
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    lines = ["context first\n", "context middle\n", "new change\n", "context last\n"]
    path.write_text("".join(lines))
    path.chmod(0o751)

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main")
        async with app.run_test(size=(100, 25)) as pilot:
            await pilot.press(*(["down"] * (line - 1)))
            screen = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
            assert f"▶{line}" in screen
            await pilot.press("n")
            assert not app.screen.query("#insert-editor")
            await pilot.press("i", "n", "o", "t", "e", "enter")
            assert path.read_text() == "".join([*lines[: line - 1], "note\n", *lines[line - 1 :]])
            assert path.stat().st_mode & 0o777 == 0o751

    asyncio.run(run())


def test_insert_copies_typed_tab_indentation(tmp_path: Path) -> None:
    path = tmp_path / "example.txt"
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path.write_text("old\n")
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    path.write_text("displayed\n")

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main")
        async with app.run_test() as pilot:
            await pilot.press("i", "tab", "x", "ctrl+s")
            assert path.read_text() == "displayed\n"
            assert app.screen.query_one("#insert-editor", TextArea).text == "\tx"
            await pilot.press("shift+enter", "y", "enter")
            assert path.read_text() == "\tx\n\ty\ndisplayed\n"

    asyncio.run(run())


def test_insert_preserves_final_empty_editor_line(tmp_path: Path) -> None:
    path = tmp_path / "example.txt"
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path.write_text("old\n")
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    path.write_text("displayed\n")

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main")
        async with app.run_test() as pilot:
            await pilot.press("i", "n", "o", "t", "e", "shift+enter", "enter")
            assert path.read_text() == "note\n\ndisplayed\n"
            assert app.screen.query_one("#diff-view", DiffView).code_modified == path.read_text()

    asyncio.run(run())


def test_insert_refuses_changed_displayed_file(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "example.txt"
    path.write_text("displayed\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path.write_text("old\n")
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    path.write_text("displayed\n")
    git = branchdiff.GitHelper()

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main", git=git)
        async with app.run_test() as pilot:
            notify = MagicMock()
            monkeypatch.setattr(app.screen, "notify", notify)
            path.write_text("agent added\ndisplayed\n")
            await pilot.press("i", "x", "enter")
            assert path.read_text() == "agent added\ndisplayed\n"
            message = str(notify.call_args).lower()
            assert all(word in message for word in ("copy", "escape", "refresh"))
            assert app.screen.query_one("#insert-editor", TextArea).text == "x"
            await pilot.press("escape", "r")
            assert path.read_text() == "agent added\ndisplayed\n"

    asyncio.run(run())


@pytest.mark.parametrize("key", ["i", "e"])
def test_line_write_refuses_file_changed_during_save(tmp_path: Path, monkeypatch, key: str) -> None:
    path = tmp_path / "example.txt"
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path.write_text("old\n")
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    path.write_text("displayed\n")
    chmod = os.chmod

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main")
        async with app.run_test() as pilot:
            notify = MagicMock()
            monkeypatch.setattr(app.screen, "notify", notify)

            def change_during_save(*args, **kwargs):
                chmod(*args, **kwargs)
                path.write_text("agent added\ndisplayed\n")

            monkeypatch.setattr(branchdiff.os, "chmod", change_during_save)
            await pilot.press(key, "f7", "x", "enter")
            assert path.read_text() == "agent added\ndisplayed\n"
            assert app.screen.query_one("#insert-editor", TextArea).text == "x"
            assert "changed" in str(notify.call_args).lower()
            assert sorted(p.name for p in tmp_path.iterdir()) == [".git", "example.txt"]

    asyncio.run(run())


@pytest.mark.parametrize("key", ["i", "e"])
def test_line_write_failure_preserves_file(tmp_path: Path, monkeypatch, key: str) -> None:
    path = tmp_path / "example.txt"
    path.write_bytes(b"  displayed\r\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path.write_text("old\n")
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    path.write_bytes(b"  displayed\r\n")
    git = branchdiff.GitHelper()

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main", git=git)
        async with app.run_test() as pilot:
            notify = MagicMock()
            monkeypatch.setattr(app.screen, "notify", notify)
            fdopen = os.fdopen

            def fail_write(fd, *args, **kwargs):
                file = fdopen(fd, *args, **kwargs)
                wrapper = MagicMock()
                wrapper.__enter__.return_value = wrapper
                wrapper.__exit__.side_effect = lambda *args: file.close()

                def write_partial(text):
                    file.write(text[:2])
                    raise OSError("disk error")

                wrapper.write.side_effect = write_partial
                return wrapper

            monkeypatch.setattr(branchdiff.os, "fdopen", fail_write)
            await pilot.press(key)
            editor = app.screen.query_one("#insert-editor", TextArea)
            assert editor.text == ("displayed" if key == "e" else "")
            assert "Enter: save, Shift+Enter: newline, Escape: cancel" in "\n".join(
                strip.text for strip in app.screen._compositor.render_strips()
            )
            await pilot.press("f7", "x", "shift+enter", "y", "enter")
            assert path.read_bytes() == b"  displayed\r\n"
            assert app.screen.query_one("#insert-editor", TextArea).text == "x\ny"
            assert "disk error" in str(notify.call_args).lower()
            assert sorted(p.name for p in tmp_path.iterdir()) == [".git", "example.txt"]
            monkeypatch.setattr(branchdiff.os, "fdopen", fdopen)
            await pilot.press("enter")
            suffix = b"  displayed\r\n" if key == "i" else b""
            assert path.read_bytes() == b"  x\r\n  y\r\n" + suffix

    asyncio.run(run())


def test_insert_preserves_crlf(tmp_path: Path) -> None:
    path = tmp_path / "example.txt"
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path.write_bytes(b"old\r\n")
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    path.write_bytes(b"displayed\r\n")

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main")
        async with app.run_test() as pilot:
            await pilot.press("i", "a", "shift+enter", "b", "enter")
            assert path.read_bytes() == b"a\r\nb\r\ndisplayed\r\n"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("target", "keys", "expected"),
    [
        (b"\t changed\r\n", ("x", "shift+enter", "y"), b"\t changedx\r\n\t y\r\n"),
        (b"\t changed\r", ("x", "shift+enter", "y"), b"\t changedx\r\t y\r"),
        (b"\t changed\n", ("x", "shift+enter", "y"), b"\t changedx\n\t y\n"),
        (b"\t changed", ("x", "shift+enter", "y"), b"\t changedx\r\n\t y"),
        (b"\t changed\r\n", (), b"\t changed\r\n"),
        (b"\t \r\n", (), b"\t \r\n"),
    ],
)
def test_edit_preserves_target_ending_and_skips_unchanged_writes(
    tmp_path: Path, target: bytes, keys: tuple[str, ...], expected: bytes
) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path = tmp_path / "example.txt"
    path.write_bytes(b"context\r\nold\r\n")
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    path.write_bytes(b"context\r\n" + target)
    before = path.stat()

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main")
        async with app.run_test() as pilot:
            await pilot.press("down", "e")
            editor = app.screen.query_one("#insert-editor", TextArea)
            assert editor.text == target.strip(b" \t\r\n").decode()
            await pilot.press(*keys, "enter")
            assert path.read_bytes() == b"context\r\n" + expected
            if not keys:
                after = path.stat()
                assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

    asyncio.run(run())


def test_insert_does_not_indent_empty_lines(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path = tmp_path / "example.txt"
    path.write_text("old\n")
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    path.write_text("\tdisplayed\n")

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main")
        async with app.run_test() as pilot:
            await pilot.press("i", "x", "shift+enter", "shift+enter", "y", "enter")
            assert path.read_text() == "\tx\n\n\ty\n\tdisplayed\n"

    asyncio.run(run())


@pytest.mark.parametrize("edit", ["insert", "delete"])
def test_edit_in_later_separated_hunk_keeps_viewport(
    tmp_path: Path, edit: str, monkeypatch
) -> None:
    path = tmp_path / "example.txt"
    lines = [f"line {i}\n" for i in range(80)]
    original = "".join(lines)
    lines[2] = "first change\n"
    lines[60] = "later change\n"
    lines[61] = "successor " + "." * 15 + "KEEP HERE" + "." * 50 + "\n"
    path.write_text("".join(lines))

    async def run() -> None:
        app = _diff_against(path, original)
        async with app.run_test(size=(100, 25)) as pilot:
            view = app.screen.query_one("#diff-view", DiffView)
            assert len(view.grouped_opcodes) == 2
            await pilot.pause()
            app.screen._selected_line = 60
            view.mark_line(60, screen_row=8)
            view.scroll_code_to(14, immediate=True)
            await pilot.pause()
            assert view.scroll_y > 0 and view.code_scroll_x == 14
            assert any("▶60" in strip.text for strip in app.screen._compositor.render_strips())
            await pilot.press("down", "right")
            assert app.screen._selected_line == 61 and view.code_scroll_x == 15
            before = [strip.text for strip in app.screen._compositor.render_strips()]
            row = next(i for i, text in enumerate(before) if "▶61" in text)
            assert "KEEP HERE" in before[row + 1], "\n".join(before)
            column = before[row + 1].index("KEEP HERE")
            expected = "".join(
                [*lines[:60], "x\n", *lines[60:]]
                if edit == "insert"
                else [*lines[:60], *lines[61:]]
            )
            successor_row = row + 2 if edit == "insert" else row
            replacement_frames = []
            display = app._display

            def capture_paint(screen, update):
                if update is not None and not app._batch_count:
                    diff = next(iter(screen.query(DiffView)), None)
                    if diff is not None and diff.code_modified == expected:
                        replacement_frames.append(
                            [strip.text for strip in screen._compositor.render_strips()]
                        )
                display(screen, update)

            monkeypatch.setattr(app, "_display", capture_paint)
            if edit == "insert":
                await pilot.press("i", "x", "enter")
            else:
                await pilot.press("d")
            assert path.read_text() == expected
            assert app.screen.query_one("#diff-view", DiffView).code_modified == expected
            assert replacement_frames
            for frame in replacement_frames:
                assert "▶61" in frame[row], "\n".join(frame)
                assert frame[successor_row].index("KEEP HERE") == column

    asyncio.run(run())


def test_line_selection_scrolls_only_when_leaving_viewport(tmp_path: Path) -> None:
    path = tmp_path / "example.txt"
    lines = [f"line {i}\n" for i in range(80)]
    original = "".join(lines)
    lines[60] = "later change\n"
    path.write_text("".join(lines))

    async def run() -> None:
        app = _diff_against(path, original)
        async with app.run_test(size=(100, 25)) as pilot:
            view = app.screen.query_one("#diff-view", DiffView)
            selectable = view.working_tree_lines
            await pilot.press("down")
            assert app.screen._selected_line == selectable[1]
            assert view.scroll_y == 0
            await pilot.press(*(["down"] * (len(selectable) - 2)))
            assert app.screen._selected_line == selectable[-1]
            bottom_scroll = view.scroll_y
            assert bottom_scroll > 0
            screen = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
            assert f"▶{app.screen._selected_line}" in screen, screen
            await pilot.press("up")
            assert app.screen._selected_line == selectable[-2]
            assert view.scroll_y == bottom_scroll
            await pilot.press(*(["up"] * (len(selectable) - 2)))
            assert app.screen._selected_line == selectable[0]
            assert 0 < view.scroll_y < bottom_scroll
            screen = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
            assert f"▶{app.screen._selected_line}" in screen, screen

    asyncio.run(run())


def _diff_against(path: Path, original: str) -> branchdiff.BranchDiffApp:
    git = MagicMock(spec=branchdiff.GitHelper)
    git.get_current_branch.return_value = "main"
    git.get_upstream.return_value = None
    git.get_head_sha.return_value = "0123456789ab"
    git.get_ahead_behind.return_value = (0, 0)
    git.remote_url.return_value = None
    git.get_changed_files.return_value = [path.name]
    git.get_file_diff.side_effect = lambda *_: (original, path.read_text())
    return branchdiff.BranchDiffApp([path.name], path.parent, "main", git=git)


def test_delete_line_removes_selected_line(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    path = tmp_path / "example.txt"
    path.write_text("first\nlast\n")
    subprocess.run(["git", "add", path.name], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    path.write_text("first\n  added\n  kept\nlast\n")

    async def run() -> None:
        app = branchdiff.BranchDiffApp([path.name], tmp_path, "main")
        async with app.run_test(size=(100, 25)) as pilot:
            await pilot.press("down")
            assert app.screen._selected_line == 2
            await pilot.press("d")
            assert path.read_text() == "first\n  kept\nlast\n"
            assert app.screen._selected_line == 2
            screen = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
            assert "▶2" in screen, screen
            assert "added" not in screen

    asyncio.run(run())


def test_insert_after_switching_files_targets_selected_file(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("old first\n")
    second.write_text("old second\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    first.write_text("changed first\n")
    second.write_text("changed second\n")

    async def run() -> None:
        app = branchdiff.BranchDiffApp([first.name, second.name], tmp_path, "main")
        async with app.run_test(size=(100, 25)) as pilot:
            await pilot.press("k")
            assert app.screen.query_one("#diff-view", DiffView).code_modified == "changed second\n"
            await pilot.press("i", "x", "enter")
            assert first.read_text() == "changed first\n"
            assert second.read_text() == "x\nchanged second\n"
            assert (
                app.screen.query_one("#diff-view", DiffView).code_modified == "x\nchanged second\n"
            )

    asyncio.run(run())


def test_branchdiff_shows_a_message_and_blocks_line_edits_for_a_binary_file(
    tmp_path: Path, monkeypatch
) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    text_file = tmp_path / "notes.txt"
    text_file.write_text("old\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=tmp_path, check=True)
    text_file.write_text("new\n")
    binary = tmp_path / "blob.wasm"
    binary.write_bytes(b"\x00asm\x99\x98\xff")

    notifications: list[str] = []
    monkeypatch.setattr(
        branchdiff.BranchDiffScreen,
        "notify",
        lambda self, message, **kwargs: notifications.append(str(message)),
    )

    async def run() -> None:
        app = branchdiff.BranchDiffApp(["notes.txt", "blob.wasm"], tmp_path, "main")
        async with app.run_test(size=(100, 25)) as pilot:
            await pilot.press("k")
            await pilot.pause()
            screen = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
            assert "Diff not available for binary files" in screen, screen
            await pilot.press("i")
            await pilot.press("e")
            await pilot.press("d")
            assert binary.read_bytes() == b"\x00asm\x99\x98\xff"
            await pilot.press("j")
            await pilot.pause()
            assert app.screen.query_one("#diff-view", DiffView).code_modified == "new\n"

    asyncio.run(run())
    assert notifications == [
        "Cannot edit a binary file",
        "Cannot edit a binary file",
        "Could not delete line: blob.wasm is a binary file",
    ]
