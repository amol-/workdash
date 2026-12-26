import asyncio
import http.client
import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from textual.app import App
from textual.widgets import Markdown, OptionList, Static

from gh_work_state_fake import (
    HEAD_SHA,
    FakeGitHub,
    check_run,
    failure,
    todo_body,
)
from view_fake import (
    ISSUE_URL,
    fake_gh_view_run,
    issue,
    issue_routes,
    pull_request_routes,
    sub_issue,
)
from workdash import github_client, launcher, view
from workdash.config import WorkdashConfig
from workdash.control.client import WorkdashControlClient
from workdash.control.session import WorkdashControlError, WorkdashSession
from workdash.git import GitHelper
from workdash.workdash import main


@pytest.fixture(autouse=True)
def _no_workdash_server(monkeypatch):
    def unavailable(*args, **kwargs):
        raise ConnectionRefusedError

    monkeypatch.delenv("ZELLIJ_SESSION_NAME", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", unavailable)
    # A loopback address bypasses the proxy opener, so refusing at the handler keeps
    # every opener proxy-free and offline.
    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", unavailable)


@pytest.fixture(autouse=True)
def _restored_path(monkeypatch):
    # `workdash view` adds its own bin directory to PATH, outside `monkeypatch`.
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))


def _capture(monkeypatch) -> list[view.Document]:
    documents: list[view.Document] = []
    monkeypatch.setattr(view, "show_document", documents.append)
    return documents


@pytest.fixture
def document(tmp_path, monkeypatch) -> Path:
    """A local document to view, with `gh` answering for one issue behind it."""
    path = tmp_path / "report.md"
    path.write_text("# Report", encoding="utf-8")
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(issue_routes()))
    return path


@pytest.fixture
def dashboard_requests(monkeypatch) -> MagicMock:
    """Record the viewer's dashboard requests and answer them from ``side_effect``."""
    request = MagicMock()
    monkeypatch.setattr(WorkdashControlClient, "request", request)
    return request


@pytest.fixture
def launching_session(monkeypatch) -> None:
    """Point the viewer at a loopback dashboard in this Zellij session."""
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "viewer-session")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:8765")
    monkeypatch.setattr(view, "load_config", WorkdashConfig)


def test_view_pull_request_document_reports_ci_reviews_and_threads(monkeypatch):
    documents = _capture(monkeypatch)
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12"] = issue(pull_request={"url": "pulls/12"})
    routes["pr view 12 --repo owner/repo"] = {
        "isDraft": True,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "unit tests",
                "conclusion": "FAILURE",
                "detailsUrl": "https://ci/unit",
            },
            {
                "__typename": "CheckRun",
                "name": "lint",
                "conclusion": "SUCCESS",
                "detailsUrl": "https://ci/lint",
            },
            {
                "__typename": "StatusContext",
                "context": "docs",
                "state": "PENDING",
                "targetUrl": "https://ci/docs",
            },
        ],
        "reviews": [{"author": {"login": "reviewer"}, "state": "APPROVED", "body": "Looks good"}],
    }
    hunk = "\n".join(f" line {number}" for number in range(20))
    routes["api graphql"] = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "isResolved": True,
                                "isOutdated": False,
                                "path": "src/app.py",
                                "line": 42,
                                "comments": {
                                    "nodes": [
                                        {
                                            "author": {"login": "reviewer"},
                                            "body": "Rename this",
                                            "diffHunk": hunk,
                                        }
                                    ]
                                },
                            },
                            {
                                "isResolved": False,
                                "isOutdated": True,
                                "path": "src/cli.py",
                                "line": None,
                                "comments": {"nodes": []},
                            },
                        ]
                    }
                }
            }
        }
    }
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes))

    assert view.run_view("owner/repo#12") == 0

    document = documents[0].content
    assert "**Draft:** yes" in document
    assert "**Mergeable:** MERGEABLE" in document
    assert "**Merge state:** CLEAN" in document
    assert "**Review:** APPROVED" in document
    assert "## Sub-issues (2)\n\n" in document
    assert "└─ └─ [owner/repo#14]" in document
    assert "**Parent status:**" not in document
    assert "## CI — failure" in document
    assert "1 of 3 checks passing." in document
    assert "- [unit tests](https://ci/unit) — FAILURE" in document
    assert "lint" not in document and "docs" not in document
    assert "## Reviews (1)" in document
    assert "### @reviewer — APPROVED" in document
    assert "Looks good" in document
    assert "## Review threads (2)" in document
    assert "### src/app.py:42 — resolved" in document
    assert "### src/cli.py:? — outdated" in document
    assert (
        "```diff\n" + "\n".join(f" line {number}" for number in range(10, 20)) + "\n```" in document
    )
    assert "## Comments (1)" in document


def test_view_reports_error_status_as_failing_ci(monkeypatch):
    documents = _capture(monkeypatch)
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12"] = issue(pull_request={})
    routes["pr view 12 --repo owner/repo"] = {
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "",
        "statusCheckRollup": [
            {"context": "build", "state": "ERROR", "targetUrl": "https://ci/build"}
        ],
    }
    routes["api graphql"] = {
        "data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}
    }
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes))

    assert view.run_view("owner/repo#12") == 0
    assert "## CI — failure" in documents[0].content
    assert "- [build](https://ci/build) — ERROR" in documents[0].content


@pytest.mark.parametrize("check_count", [20, 21])
def test_view_truncates_long_check_and_thread_lists(monkeypatch, check_count):
    documents = _capture(monkeypatch)
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12"] = issue(pull_request={"url": "pulls/12"})
    routes["pr view 12 --repo owner/repo"] = {
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "",
        "statusCheckRollup": [
            {"__typename": "CheckRun", "name": f"check {number}", "conclusion": "FAILURE"}
            for number in range(check_count)
        ],
        "reviews": [],
    }
    routes["api graphql"] = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {"isResolved": False, "isOutdated": False, "path": "a.py", "line": 1}
                            for _ in range(51)
                        ]
                    }
                }
            }
        }
    }
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes))

    assert view.run_view("owner/repo#12") == 0

    document = documents[0].content
    assert "**Review:** none" in document
    assert "## Reviews (0)" in document
    assert "*No reviews.*" in document
    assert "## CI — failure" in document
    assert ("*Truncated to the first 20 failing checks.*" in document) == (check_count > 20)
    assert "- [check 19]" in document and "- [check 20]" not in document
    assert "## Review threads (50)" in document
    assert "*Truncated to the first 50 review threads.*" in document


def test_view_preserves_description_without_guessing_references(monkeypatch):
    documents = _capture(monkeypatch)
    routes = issue_routes()
    body = (
        "# Original heading\n\n- [ ] Fix #12\nUse #123456 for the button\n"
        "See #34 and [details](https://example.com/#456).\n\n"
        "`#123`\n\n```\n#789\n```\n"
    )
    routes["api repos/owner/repo/issues/12"] = issue(body=body)
    commands = []
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes, recorded=commands))

    assert view.run_view("owner/repo#12") == 0
    assert f"## Description\n\n{body}\n" in documents[0].content
    assert "## Referenced items" not in documents[0].content
    assert ["gh", "api", "repos/owner/repo/issues/34"] not in commands


def test_view_loads_all_pages_of_subissues_and_comments(monkeypatch):
    documents = _capture(monkeypatch)
    routes = issue_routes()
    run = fake_gh_view_run(routes)

    def gh(command, **kwargs):
        result = run(command, **kwargs)
        if "--paginate" in command:
            pages = [json.loads(result.stdout)]
            if "issues/12/sub_issues" in command[2]:
                pages.append(
                    [
                        {
                            "number": 99,
                            "title": "Later child",
                            "state": "open",
                            "html_url": "https://github.com/owner/repo/issues/99",
                            "sub_issues_summary": {"total": 0},
                        }
                    ]
                )
            if "issues/12/comments" in command[2]:
                pages.append(
                    [
                        {
                            "user": {"login": "later"},
                            "body": "Later comment",
                            "created_at": "2026-01-01",
                        }
                    ]
                )
            result.stdout = "\n".join(json.dumps(page) for page in pages)
        return result

    monkeypatch.setattr(view.subprocess, "run", gh)
    assert view.run_view("owner/repo#12") == 0
    assert "Later child" in documents[0].content
    assert "Later comment" in documents[0].content


def test_view_shows_thread_replies_and_comment_truncation(monkeypatch):
    documents = _capture(monkeypatch)
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12"] = issue(pull_request={})
    routes["pr view 12 --repo owner/repo"] = {
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "",
    }
    routes["api graphql"] = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "path": "a.py",
                                "line": 1,
                                "comments": {
                                    "nodes": [
                                        {"author": {"login": "one"}, "body": "first"},
                                        {"author": {"login": "two"}, "body": "reply"},
                                    ],
                                    "pageInfo": {"hasNextPage": True},
                                },
                            }
                        ]
                    }
                }
            }
        }
    }
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes))
    assert view.run_view("owner/repo#12") == 0
    assert "**@one**" in documents[0].content and "**@two**" in documents[0].content
    assert "reply" in documents[0].content
    assert "comments truncated" in documents[0].content.lower()


def test_view_command_finds_workdash_local_gh(monkeypatch, tmp_path):
    import shlex

    from workdash import launcher, workdash

    documents = _capture(monkeypatch)
    local_bin = tmp_path / "bin"
    local_bin.mkdir()
    gh = local_bin / "gh"
    payload = json.dumps(issue(body="No references."))
    gh.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  'api repos/owner/repo/issues/12') printf %s {shlex.quote(payload)} ;;\n"
        "  *) printf '[]' ;;\n"
        "esac\n"
    )
    gh.chmod(0o755)
    monkeypatch.setattr(launcher, "_WORKDASH_LOCAL_BIN", local_bin)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    assert workdash.main(["view", "owner/repo#12"]) == 0
    assert "# Crash on startup" in documents[0].content
    assert "No references." in documents[0].content


@pytest.mark.parametrize("state", ["FAILURE", "PENDING"])
def test_view_counts_checks_beyond_first_page(monkeypatch, state):
    documents = _capture(monkeypatch)
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12"] = issue(pull_request={})
    routes["pr view 12 --repo owner/repo"] = {
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "",
        "headRefOid": "abc",
        "statusCheckRollup": [{"conclusion": "SUCCESS"}] * 100,
    }
    routes["api graphql"] = {
        "data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}
    }
    run = fake_gh_view_run(routes)

    def gh(command, **kwargs):
        if command[:3] == ["gh", "api", "graphql"] and "statusCheckRollup" in command[-1]:
            second = "cursor-1" in command[-1]
            checks = (
                [{"name": "late", "conclusion": state, "detailsUrl": "https://ci/late"}]
                if second
                else [{"conclusion": "SUCCESS"}] * 100
            )
            payload = {
                "data": {
                    "repository": {
                        "object": {
                            "statusCheckRollup": {
                                "state": state,
                                "contexts": {
                                    "nodes": checks,
                                    "pageInfo": {
                                        "hasNextPage": not second,
                                        "endCursor": "cursor-1" if not second else None,
                                    },
                                },
                            }
                        }
                    }
                }
            }
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        return run(command, **kwargs)

    monkeypatch.setattr(view.subprocess, "run", gh)
    assert view.run_view("owner/repo#12") == 0
    assert f"## CI — {state.lower()}" in documents[0].content
    assert "100 of 101 checks passing." in documents[0].content
    assert ("[late](https://ci/late)" in documents[0].content) == (state == "FAILURE")


def test_view_uses_github_rollup_independently_of_check_states(monkeypatch):
    documents = _capture(monkeypatch)
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12"] = issue(pull_request={})
    routes["pr view 12 --repo owner/repo"] = {
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "",
        "statusCheckRollup": [
            {"name": "build", "conclusion": "FAILURE", "detailsUrl": "https://ci/build"}
        ],
    }
    routes["api graphql"] = {
        "data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}
    }
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes, rollup_state="PENDING"))

    assert view.run_view("owner/repo#12") == 0
    assert "## CI — pending" in documents[0].content
    assert "0 of 1 checks passing." in documents[0].content
    assert "- [build](https://ci/build) — FAILURE" in documents[0].content


def test_view_nested_subissues_across_repositories(monkeypatch):
    documents = _capture(monkeypatch)
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12/sub_issues"] = [
        {
            "number": 13,
            "title": "Cross-repository child",
            "state": "open",
            "html_url": "https://github.com/other/project/issues/13",
            "sub_issues_summary": {"total": 1},
        }
    ]
    routes["api repos/other/project/issues/13/sub_issues"] = [
        {
            "number": 14,
            "title": "Nested child",
            "state": "closed",
            "html_url": "https://github.com/other/project/issues/14",
            "sub_issues_summary": {"total": 0},
        }
    ]
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes))

    assert view.run_view("owner/repo#12") == 0
    assert (
        "| └─ [other/project#13](https://github.com/other/project/issues/13) | open |"
        in documents[0].content
    )
    assert (
        "| └─ └─ [other/project#14](https://github.com/other/project/issues/14) | closed |"
        in documents[0].content
    )


@pytest.mark.parametrize(
    ("target", "origin"),
    [
        (ISSUE_URL, None),
        ("owner/repo#12", None),
        ("12", "git@github.com:owner/repo.git"),
        ("#12", "git@github.com:owner/repo.git"),
        # A bare number reads the origin remote even when that remote is not GitHub.
        ("#12", "git@codeberg.org:owner/repo.git"),
    ],
)
def test_view_github_target_spellings_name_the_same_item(monkeypatch, target, origin):
    documents = _capture(monkeypatch)
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(issue_routes()))
    monkeypatch.setattr(GitHelper, "get_repo_root", lambda *args, **kwargs: "/repo")
    monkeypatch.setattr(GitHelper, "remote_url", lambda *args: origin)

    assert view.run_view(target) == 0
    assert f"**Item:** [owner/repo#12]({ISSUE_URL})" in documents[0].content


def test_item_shaped_argument_is_an_item_even_when_a_file_matches(tmp_path, monkeypatch):
    collision = tmp_path / "owner/repo#ISSUE-12"
    collision.parent.mkdir()
    collision.write_text("# Local notes", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(issue_routes()))
    documents = _capture(monkeypatch)

    assert view.run_view("owner/repo#ISSUE-12") == 0
    [document] = documents
    assert f"**Item:** [owner/repo#12]({ISSUE_URL})" in document.content
    assert document.source == ISSUE_URL


def test_workdash_id_is_not_a_document_argument(tmp_path, monkeypatch, capsys):
    """A targeted-todo ID names a launch item, so as a document it is read as a file."""
    monkeypatch.chdir(tmp_path)
    commands = []
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(issue_routes(), recorded=commands))
    documents = _capture(monkeypatch)

    assert main(["view", "owner/repo#ISSUE-WT12"]) == 1

    assert documents == [] and commands == []
    assert "Failed to read owner/repo#ISSUE-WT12" in capsys.readouterr().err


def test_issue_document_ends_with_generation_timestamp(monkeypatch):
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(issue_routes()))

    document = view.load_document(ISSUE_URL)

    assert document.content.splitlines()[-1].startswith("*Generated from `gh` at ")
    assert document.content.rstrip().endswith("UTC.*")


def test_view_reports_a_failed_github_lookup(monkeypatch, capsys):
    documents = _capture(monkeypatch)
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(issue_routes(), fails=True))

    assert view.run_view(ISSUE_URL) == 1
    assert documents == []
    assert "Failed to fetch GitHub data with gh: no such issue" in capsys.readouterr().err


@pytest.mark.parametrize("path_arg", ["notes.md", "notes/chapter.md"])
def test_view_reads_a_local_file_without_contacting_github(monkeypatch, tmp_path, path_arg):
    documents = _capture(monkeypatch)
    commands = []
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run({}, recorded=commands))
    monkeypatch.chdir(tmp_path)
    path = tmp_path / path_arg
    path.parent.mkdir(exist_ok=True)
    path.write_text("# Local notes\n\nlocal body", encoding="utf-8")

    assert main(["view", path_arg]) == 0

    assert commands == []
    assert documents[0].content == "# Local notes\n\nlocal body"
    assert documents[0].source == path.resolve().as_uri()


def test_view_reads_a_file_url(monkeypatch, tmp_path):
    documents = _capture(monkeypatch)
    path = tmp_path / "notes with spaces.md"
    path.write_text("# Local notes\n\nlocal body\n", encoding="utf-8")

    assert view.run_view(path.as_uri()) == 0

    assert documents[0].content == "# Local notes\n\nlocal body\n"
    assert documents[0].source == path.resolve().as_uri()


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("a missing file.md", "Failed to read a missing file.md"),
        ("file://elsewhere/missing.md", "Unsupported file URL"),
        (
            "ftp://example.test/doc.md",
            "Unsupported target ftp://example.test/doc.md: expected a local path, a file URL, "
            "an HTTP(S) URL, or a GitHub issue or pull request.",
        ),
    ],
)
def test_view_reports_a_target_it_cannot_read(monkeypatch, capsys, tmp_path, target, message):
    monkeypatch.chdir(tmp_path)
    documents = _capture(monkeypatch)

    assert view.run_view(target) == 1

    assert documents == []
    assert message in capsys.readouterr().err


def test_view_reports_a_document_it_cannot_decode(monkeypatch, capsys, tmp_path):
    documents = _capture(monkeypatch)
    path = tmp_path / "latin.md"
    path.write_bytes("# Caf\xe9".encode("latin-1"))

    assert view.run_view(str(path)) == 1

    assert documents == []
    assert f"Failed to read {path}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (urllib.error.URLError("no route to host"), "<urlopen error no route to host>"),
        (http.client.IncompleteRead(b"# partial"), "IncompleteRead(9 bytes read)"),
    ],
)
def test_view_reports_a_remote_document_it_cannot_fetch(monkeypatch, capsys, error, reason):
    documents = _capture(monkeypatch)
    monkeypatch.setattr(urllib.request, "urlopen", MagicMock(side_effect=error))

    assert view.run_view("https://docs.example/guide.md") == 1

    assert documents == []
    assert f"Failed to read https://docs.example/guide.md: {reason}" in capsys.readouterr().err


def _run_viewer(monkeypatch, exercise) -> None:
    """Patch ``App.run`` so ``exercise(pilot, app)`` runs under ``run_test``."""

    def run(app):
        async def session():
            async with app.run_test(size=(80, 24), notifications=True) as pilot:
                await pilot.pause()
                await exercise(pilot, app)

        asyncio.run(session())

    monkeypatch.setattr(App, "run", run)


def _run_view(monkeypatch, arguments, exercise) -> int:
    """Show a document through the CLI, exercising the viewer it opens."""
    _run_viewer(monkeypatch, exercise)
    return main(["view", *arguments])


async def _wait_viewer(pilot, condition):
    async with asyncio.timeout(4):
        while not condition():
            await pilot.pause(0.01)


async def _press_when_offered(pilot, app, *keys):
    """Wait until the launch actions are offered, then press ``keys``."""
    await _wait_viewer(pilot, lambda: app.screen.active_bindings[keys[0]].enabled is True)
    await pilot.press(*keys)


def _viewer_status(app) -> str:
    return app.query_one("#status", Static).render().plain


def _menu_agents(app):
    options = app.screen.query_one(OptionList)
    return [str(options.get_option_at_index(index).prompt) for index in range(options.option_count)]


def test_viewer_quits_while_dashboard_discovery_finishes(monkeypatch):
    async def exercise():
        release = asyncio.Event()
        started = asyncio.Event()

        async def discover(_call):
            started.set()
            await release.wait()
            raise WorkdashControlError("server_unreachable", "No Workdash server")

        monkeypatch.setattr(view, "_in_daemon", discover)
        document = view.Document("# Issue", ISSUE_URL, view.parse_github_item_url(ISSUE_URL))
        app = view._MarkdownApp(document, "test-browser", False)
        close_all = app._close_all

        async def close_and_finish_discovery():
            await close_all()
            release.set()
            await app.workers.wait_for_complete()

        monkeypatch.setattr(app, "_close_all", close_and_finish_discovery)
        async with app.run_test():
            await asyncio.wait_for(started.wait(), 2)

    asyncio.run(exercise())


def test_viewer_opens_a_github_item_link_without_launching_anything(
    document, dashboard_requests, monkeypatch
):
    dashboard_requests.side_effect = WorkdashControlError(
        "server_unreachable", "No Workdash server"
    )
    launched = []
    monkeypatch.setattr(launcher, "open_in_browser", lambda *args, **kwargs: launched.append(args))
    shown = []

    async def exercise(pilot, app):
        app.follow(ISSUE_URL)
        viewer = app.query_one(view._DocumentViewer)
        await _wait_viewer(
            pilot,
            lambda: (
                viewer.document.source.startswith("# Crash")
                and "unavailable" in _viewer_status(app)
            ),
        )
        shown.append(viewer.document.source)
        shown.append(_viewer_status(app))
        shown.append("b" in app.screen.active_bindings)

    assert _run_view(monkeypatch, [str(document)], exercise) == 0

    assert shown[0].startswith("# Crash on startup\n")
    assert "No Workdash server" in shown[1]
    assert shown[2] is True
    assert launched == []


@pytest.mark.parametrize("session", [None, "workdash-current"], ids=["standalone", "zellij"])
def test_viewer_follows_a_pull_request_without_launching_or_replacing_a_process(
    document, monkeypatch, session
):
    if session is not None:
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", session)
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(pull_request_routes()))
    pane = MagicMock()
    replace = MagicMock()
    monkeypatch.setattr(launcher.zellij, "open_viewer", pane)
    monkeypatch.setattr(os, "execvp", replace)
    opener = MagicMock()
    monkeypatch.setattr(launcher, "open_in_browser", opener)

    async def exercise(pilot, app):
        app.follow("https://github.com/owner/repo/pull/12")
        viewer = app.query_one(view._DocumentViewer)
        await _wait_viewer(
            pilot,
            lambda: (
                viewer.document.source.startswith("# Crash")
                and "unavailable" in _viewer_status(app)
            ),
        )
        assert app.is_running
        assert viewer.document.source.startswith("# Crash on startup\n")
        assert "**Draft:** yes" in viewer.document.source

    assert _run_view(monkeypatch, [str(document)], exercise) == 0

    pane.assert_not_called()
    replace.assert_not_called()
    opener.assert_not_called()


def test_project_cannot_confirm_parent_readiness_when_a_closed_childs_tree_is_unavailable(
    monkeypatch,
):
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12/sub_issues"] = [
        sub_issue(13, children=1, state="closed")
    ]
    project = FakeGitHub(subprocess.run)
    project.add_issue("owner/repo#12")
    project.add_issue("owner/repo#13", state="CLOSED", parent="owner/repo#12")
    gh_run = fake_gh_view_run(routes, project=project)

    def run(command, **kwargs):
        if "repos/owner/repo/issues/13/sub_issues?per_page=100" in command:
            raise failure("HTTP 403")
        return gh_run(command, **kwargs)

    monkeypatch.setattr(view.subprocess, "run", run)

    document = view.load_document("owner/repo#12").content

    assert document.startswith("# Crash on startup\n")
    assert "## Description" in document and "## Comments (1)" in document
    assert "[owner/repo#13](https://github.com/owner/repo/issues/13) | closed |" in document
    assert "Some sub-issues are unavailable" in document
    assert "**Parent status:** Readiness unavailable" in document
    assert "Ready on GitHub" not in document


def test_project_keeps_document_and_pr_link_when_pr_details_lookup_fails(monkeypatch):
    monkeypatch.setattr(view, "load_config", lambda: WorkdashConfig(github_username="testuser"))
    routes = issue_routes()
    routes["api repos/owner/repo/issues/14/sub_issues"] = []
    routes["api repos/owner/repo/issues/13/sub_issues"] = [sub_issue(14, children=0)]
    project = FakeGitHub(subprocess.run)
    project.add_issue("owner/repo#12")
    project.add_issue("owner/repo#13", parent="owner/repo#12")
    project.add_issue("owner/repo#14", parent="owner/repo#13")
    project.add_pull_request("owner/repo#20", closes=("owner/repo#14",))
    project.failures["ReadyPullRequests"] = failure("HTTP 403")
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes, project=project))

    document = view.load_document("owner/repo#12").content

    row = next(line for line in document.splitlines() if line.startswith("| └─ └─"))
    assert "[PR owner/repo#20](https://github.com/owner/repo/pull/20)" in row
    assert "Review and checks unavailable" in row
    assert "Readiness unavailable" in row
    assert "Linked PRs incomplete" not in row
    assert "Ready on GitHub" not in row
    assert document.startswith("# Crash on startup\n")
    assert "## Description" in document and "## Comments (1)" in document


@pytest.fixture
def two_child_project():
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12/sub_issues"] = [
        sub_issue(number, children=0) for number in (13, 14)
    ]
    project = FakeGitHub(subprocess.run)
    project.add_issue("owner/repo#12")
    for number in (13, 14):
        project.add_issue(f"owner/repo#{number}", parent="owner/repo#12")
    return routes, project


@pytest.mark.parametrize(
    "viewer_session, targeted_todo",
    [("workdash-test", False), ("workdash-test", True), ("workdash-other", False)],
)
def test_project_reports_launch_work_in_the_viewers_session(
    monkeypatch, tmp_path, two_child_project, viewer_session, targeted_todo
):
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", viewer_session)
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1")
    routes, project = two_child_project
    repo = "owner/todos" if targeted_todo else "owner/repo"
    if targeted_todo:
        project.add_issue(f"{repo}#13", parent="owner/repo#12", body=todo_body("owner/repo"))
        routes["api repos/owner/repo/issues/12/sub_issues"][0]["html_url"] = (
            f"https://github.com/{repo}/issues/13"
        )
    client = github_client.GitHubClient()
    config = WorkdashConfig(workdir=str(tmp_path), github_username="testuser")
    monkeypatch.setattr(view, "load_config", lambda: config)
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes, project=project))
    worktrees = {n: tmp_path / f"owner_repo_{n}" for n in (13, 14)}
    for worktree in worktrees.values():
        worktree.mkdir()
    session = WorkdashSession(
        config=config,
        backend=SimpleNamespace(github_client=client),
        work_items=[
            client.resolve_issue_scope(item_repo, n, todo_repository="owner/todos")[0].item
            for item_repo, n in ((repo, 13), ("owner/repo", 14))
        ],
        suggestion_markers={},
        zellij_session="workdash-test",
        primary_address=("127.0.0.1", 18765),
    )
    session.git = MagicMock()
    session.git.worktree_proves_item.side_effect = lambda path, item, **kwargs: (
        path == worktrees[item.number]
    )
    monkeypatch.setattr(
        launcher.zellij,
        "load_zellij_panes",
        lambda _: [
            {"id": 1, "title": "code_owner_repo_13", "pane_cwd": str(worktrees[14])},
            {"id": 2, "title": "code_unknown", "pane_cwd": str(tmp_path / "unknown")},
            {"id": 3, "title": "terminal_owner_repo_14", "pane_cwd": str(worktrees[14])},
            {"id": 4, "title": "code_owner_repo_14", "exited": True},
        ],
    )
    info = session.info()
    assert info["panes"][0]["item"] == (
        "owner/repo#ISSUE-WT13" if targeted_todo else "owner/repo#ISSUE-13"
    )
    assert info["panes"][0]["cwd"] == str(worktrees[14])
    monkeypatch.setattr(WorkdashControlClient, "request", lambda *args, **kwargs: info)

    document = view.load_document("owner/repo#12").content
    active = next(row for row in document.splitlines() if f"[{repo}#13]" in row)
    other = next(row for row in document.splitlines() if "[owner/repo#14]" in row)
    if viewer_session == "workdash-test":
        assert "Workdash coding pane" in active and "Ready on GitHub" not in active
    else:
        assert "Workdash coding pane" not in active and "Ready on GitHub" in active
    assert "Workdash coding pane" not in other and "Ready on GitHub" in other
    assert "Couldn’t check whether Workdash is working on" in document


def test_project_does_not_attribute_remote_panes_from_the_same_named_session(
    monkeypatch, two_child_project
):
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-test")
    monkeypatch.setenv("WORKDASH_HOST", "192.168.5.6:8765")
    routes, project = two_child_project
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes, project=project))
    open_http = MagicMock(side_effect=urllib.error.URLError(ConnectionRefusedError()))
    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", open_http)

    document = view.load_document("owner/repo#12").content

    open_http.assert_not_called()
    row = next(line for line in document.splitlines() if "[owner/repo#13]" in line)
    assert "Ready on GitHub" in row and "Workdash coding pane" not in row
    assert "Couldn’t check whether Workdash is working on" in document


@pytest.mark.parametrize("local_reply", [False, True], ids=["proxy-only", "direct-reply"])
def test_project_only_attributes_direct_panes_to_the_local_session(
    monkeypatch, two_child_project, local_reply
):
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-test")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:8765")
    monkeypatch.setenv("http_proxy", "http://proxy.example:8888")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setattr(urllib.request, "urlopen", urllib.request.build_opener().open)
    routes, project = two_child_project
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes, project=project))

    response = MagicMock(code=200)
    response.__enter__.return_value = response
    response.read.return_value = json.dumps(
        {
            "ok": True,
            "result": {
                "session": "workdash-test",
                "panes": [{"kind": "agent", "item_url": "https://github.com/owner/repo/issues/13"}],
            },
        }
    ).encode()

    def open_http(_handler, _connection, request):
        if request.has_proxy() or local_reply:
            response.geturl.return_value = request.full_url
            return response
        raise urllib.error.URLError(ConnectionRefusedError())

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", open_http)
    document = view.load_document("owner/repo#12").content

    target = next(line for line in document.splitlines() if "[owner/repo#13]" in line)
    other = next(line for line in document.splitlines() if "[owner/repo#14]" in line)
    assert ("Workdash coding pane" in target) is local_reply
    assert ("Ready on GitHub" in target) is not local_reply
    assert "Ready on GitHub" in other and "Workdash coding pane" not in other
    assert ("Couldn’t check whether Workdash is working on" in document) is not local_reply


@pytest.mark.parametrize("pane_pr, ready", [(20, False), (21, True)])
def test_project_only_counts_the_selected_repair_pane_against_readiness(
    monkeypatch, two_child_project, pane_pr, ready
):
    monkeypatch.delenv("ZELLIJ_SESSION_NAME", raising=False)
    monkeypatch.setattr(view, "load_config", lambda: WorkdashConfig(github_username="testuser"))
    routes, project = two_child_project
    project.add_pull_request(
        "owner/repo#20",
        closes=("owner/repo#13",),
        checks={HEAD_SHA: [check_run("unit tests", "FAILURE")]},
    )
    project.add_pull_request(
        "owner/repo#21", closes=("owner/repo#13",), review_decision="REVIEW_REQUIRED"
    )
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes, project=project))
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *args, **kwargs: {
            "panes": [
                {"kind": "agent", "item_url": f"https://github.com/owner/repo/pull/{pane_pr}"}
            ]
        },
    )

    document = view.load_document("owner/repo#12").content

    row = next(line for line in document.splitlines() if "[owner/repo#13]" in line)
    assert ("Ready on GitHub" in row) is ready
    pull = row.split(f"[PR owner/repo#{pane_pr}]", 1)[1].split(" · ", 1)[0]
    assert "Workdash coding pane mapped here" in pull


def test_project_reports_shared_repair_underway_through_linked_issue(
    monkeypatch, two_child_project
):
    monkeypatch.delenv("ZELLIJ_SESSION_NAME", raising=False)
    monkeypatch.setattr(view, "load_config", lambda: WorkdashConfig(github_username="testuser"))
    routes, project = two_child_project
    project.add_pull_request(
        "owner/repo#20",
        closes=("owner/repo#13", "owner/repo#14"),
        checks={HEAD_SHA: [check_run("unit tests", "FAILURE")]},
    )
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes, project=project))

    def other_issue_row():
        document = view.load_document("owner/repo#12").content
        return next(line for line in document.splitlines() if "[owner/repo#14]" in line)

    assert "Ready on GitHub" in other_issue_row()
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *args, **kwargs: {
            "panes": [{"kind": "agent", "item_url": "https://github.com/owner/repo/issues/13"}]
        },
    )

    row = other_issue_row()
    assert "Ready on GitHub" not in row
    assert "Workdash coding pane holds repair through" in row
    assert "[owner/repo#13](https://github.com/owner/repo/issues/13)" in row
    assert "Checks failing" in row


def test_project_keeps_explicit_review_decision_and_request(monkeypatch, two_child_project):
    routes, project = two_child_project
    project.add_pull_request(
        "owner/repo#20",
        closes=("owner/repo#13",),
        review_decision="APPROVED",
        review_requests=["human"],
        checks={HEAD_SHA: [check_run("unit tests")]},
    )
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes, project=project))

    document = view.load_document("owner/repo#12").content

    row = next(line for line in document.splitlines() if "[owner/repo#13]" in line)
    assert "Review approved; Review requested; Reported checks passing" in row
    assert "Ready on GitHub" not in row


@pytest.mark.parametrize(
    "state, label", [("CLOSED", "Closed without merging"), ("MERGED", "Merged")]
)
def test_project_shows_ready_issue_with_coding_pane_on_its_inactive_pr(
    monkeypatch, two_child_project, state, label
):
    monkeypatch.delenv("ZELLIJ_SESSION_NAME", raising=False)
    routes, project = two_child_project
    project.add_pull_request("owner/repo#20", closes=("owner/repo#13",), state=state)
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes, project=project))
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *args, **kwargs: {
            "panes": [
                {
                    "kind": "agent",
                    "item": "owner/repo#PR-20",
                    "item_url": "https://github.com/owner/repo/pull/20",
                }
            ]
        },
    )

    document = view.load_document("owner/repo#12").content

    row = next(line for line in document.splitlines() if "[owner/repo#13]" in line)
    issue, pull = row.split("[PR owner/repo#20]", 1)
    assert "Ready on GitHub" in issue and "Workdash coding pane" not in issue
    assert f"{label}; Workdash coding pane" in pull


def test_project_supplemental_reads_stop_at_a_deadline(monkeypatch):
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12/sub_issues"] = [
        sub_issue(number, children=0) for number in range(13, 23)
    ]
    run = fake_gh_view_run(routes)
    issue_batches = []
    clock = 0.0

    def slow_lookup(command, **kwargs):
        nonlocal clock
        if command[-1].startswith("query=query ProjectIssue"):
            issue_batches.append(command[-1])
            timeout = kwargs["timeout"]
            clock += timeout
            raise subprocess.TimeoutExpired(command, timeout)
        return run(command, **kwargs)

    monkeypatch.setattr(github_client.time, "monotonic", lambda: clock)
    monkeypatch.setattr(view.subprocess, "run", slow_lookup)

    document = view.load_document("owner/repo#12").content

    assert len(issue_batches) == 1 and "issue(number: 22)" not in issue_batches[0]
    assert "## Sub-issues (10)" in document
    for number in (13, 22):
        row = next(line for line in document.splitlines() if f"[owner/repo#{number}]" in line)
        assert "Linked PRs unavailable" in row and "Readiness unavailable" in row
    assert "Ready on GitHub" not in document


@pytest.mark.parametrize(
    ("argument", "target", "origin", "answers", "fails", "reason", "reads_github"),
    [
        # A URL, an item reference and a bare number each name an item, so none of them
        # can also carry --target.
        (
            "owner/repo#ISSUE-3",
            "owner/repo#ISSUE-12",
            None,
            {},
            False,
            "conflicts with --target",
            False,
        ),
        ("#3", "owner/repo#ISSUE-12", None, {}, False, "conflicts with --target", False),
        (ISSUE_URL, "owner/repo#ISSUE-12", None, {}, False, "conflicts with --target", False),
        # The target itself must name one item of the kind the document expects.
        ("report.md", "owner/repo#ISSUE-404", None, issue_routes(), True, "no such issue", True),
        (
            "report.md",
            "owner/repo#PR-12",
            None,
            issue_routes(),
            False,
            "is an issue; use owner/repo#ISSUE-12",
            True,
        ),
        (
            "report.md",
            "owner/repo#12",
            None,
            pull_request_routes(),
            False,
            "is a pull request; use owner/repo#PR-12",
            True,
        ),
        (
            "report.md",
            "#12",
            "git@github.com:owner/repo.git",
            pull_request_routes(),
            False,
            "is a pull request; use owner/repo#PR-12",
            True,
        ),
        (
            "report.md",
            "#12",
            "https://codeberg.org/owner/repo.git",
            {},
            False,
            "origin remote is not a GitHub repository",
            False,
        ),
        (
            "report.md",
            "#12",
            "https://github.com:8443/owner/repo.git",
            {},
            False,
            "origin remote is not a GitHub repository",
            False,
        ),
        (
            "report.md",
            "#12",
            "ssh://git@ssh.github.com:443/owner/repo.git",
            {},
            False,
            "origin remote is not a GitHub repository",
            False,
        ),
        # A target naming no GitHub item at all is refused by name, before any lookup.
        (
            "report.md",
            "notes.md",
            None,
            {},
            False,
            "expected a GitHub item ID, number or URL",
            False,
        ),
    ],
)
def test_view_rejects_a_document_and_target_it_cannot_combine(
    tmp_path,
    monkeypatch,
    capsys,
    argument,
    target,
    origin,
    answers,
    fails,
    reason,
    reads_github,
):
    (tmp_path / "report.md").write_text("# Report", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    documents = _capture(monkeypatch)
    gh = MagicMock(side_effect=fake_gh_view_run(answers, fails=fails))
    monkeypatch.setattr(view.subprocess, "run", gh)
    monkeypatch.setattr(GitHelper, "get_repo_root", lambda *args: "/repo")
    monkeypatch.setattr(GitHelper, "remote_url", lambda *args: origin)

    assert main(["view", argument, "--target", target]) == 1

    error = capsys.readouterr().err
    assert reason in error and "--target" in error
    assert documents == []
    if not reads_github:
        gh.assert_not_called()


@pytest.mark.parametrize(
    ("target", "origin", "lookup"),
    [
        ("owner/repo#ISSUE-12", None, True),
        ("owner/repo#12", None, True),
        ("#12", "git@github.com:owner/repo.git", True),
        ("#12", "owner/repo", True),
        # A URL already names the item, so it is not looked up again.
        (ISSUE_URL, None, False),
    ],
)
def test_target_identifies_item_without_rendering_it(tmp_path, monkeypatch, target, origin, lookup):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "report.md"
    path.write_text("# Report\n\n[Details](details.md)", encoding="utf-8")
    calls = []
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(issue_routes(), recorded=calls))
    monkeypatch.setattr(GitHelper, "get_repo_root", lambda *args: "/repo")
    monkeypatch.setattr(GitHelper, "remote_url", lambda *args: origin)
    documents = _capture(monkeypatch)

    assert main(["view", "report.md", "--target", target]) == 0
    [document] = documents
    assert document.item.canonical_url == ISSUE_URL
    assert document.source == path.as_uri() and document.content == path.read_text()
    assert calls == ([["gh", "api", "repos/owner/repo/issues/12"]] if lookup else [])


@pytest.mark.parametrize(
    ("recorded_target", "error"),
    [
        # A todo records its target as a bare repository or as the remote it was cloned from.
        ("https://codeberg.org/owner/repo.git", None),
        ("owner/other", "The todo does not name the requested target repository."),
        (None, "The todo does not name the requested target repository."),
    ],
)
def test_explicit_targeted_todo_uses_configured_repository(
    tmp_path, monkeypatch, capsys, recorded_target, error
):
    path = tmp_path / "report.md"
    path.write_text("# Report")
    docs = _capture(monkeypatch)
    url = "https://github.com/owner/todos/issues/12"
    routes = {
        "api repos/owner/todos/issues/12": issue(html_url=url, body=todo_body(recorded_target))
    }
    monkeypatch.setattr(view, "load_config", lambda: WorkdashConfig(todo_repository="owner/todos"))
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes))

    result = view.run_view(str(path), item_target="owner/repo#ISSUE-WT12")

    if error is None:
        assert result == 0
        assert docs[0].item.canonical_url == url and docs[0].content == "# Report"
    else:
        assert result == 1
        reported = capsys.readouterr().err
        assert "--target" in reported and error in reported
        assert not docs


def test_targeted_todo_without_a_configured_repository_is_refused(tmp_path, monkeypatch, capsys):
    path = tmp_path / "report.md"
    path.write_text("# Report")
    docs = _capture(monkeypatch)
    monkeypatch.setattr(view, "load_config", lambda: WorkdashConfig())
    run = MagicMock()
    monkeypatch.setattr(view.subprocess, "run", run)

    assert view.run_view(str(path), item_target="owner/repo#ISSUE-WT12") == 1

    reported = capsys.readouterr().err
    assert "--target" in reported and "No todo repository is configured." in reported
    assert not docs
    run.assert_not_called()


def test_launch_on_a_targeted_todo_names_the_todo(document, dashboard_requests, monkeypatch):
    routes = {
        "api repos/owner/todos/issues/12": issue(
            html_url="https://github.com/owner/todos/issues/12", body=todo_body("owner/repo")
        )
    }
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes))
    monkeypatch.setattr(view, "load_config", lambda: WorkdashConfig(todo_repository="owner/todos"))
    dashboard_requests.side_effect = [
        {"agents": {"code": ["studio"], "analyze": ["studio"]}},
        {"status": "launched", "pane_id": "terminal_17"},
    ]

    async def exercise(pilot, app):
        await _press_when_offered(pilot, app, "c", "enter")
        await _wait_viewer(pilot, lambda: "terminal_17" in _viewer_status(app))

    assert (
        _run_view(monkeypatch, [str(document), "--target", "owner/repo#ISSUE-WT12"], exercise) == 0
    )
    assert dashboard_requests.call_args_list[1:] == [
        call("code", {"target": "owner/repo#ISSUE-WT12", "agent": "studio"})
    ]


@pytest.mark.parametrize(
    ("case", "reason", "asked"),
    [
        ("no-item", "no GitHub item", []),
        ("invalid-host", "Invalid WORKDASH_HOST", []),
        ("offline", "No Workdash server", ["show_config"]),
        ("invalid-reply", "incomplete or invalid HTTP reply", ["show_config"]),
        ("upgrade", "Restart the dashboard to serve these launch actions.", ["show_config"]),
        ("no-session", "Restart the dashboard to serve these launch actions.", ["show_config"]),
    ],
)
def test_viewer_says_why_it_cannot_launch_from_this_document(
    document, dashboard_requests, monkeypatch, case, reason, asked
):
    """Every document without launch actions says why, and no press asks again."""
    refusal = {
        "offline": "server_unreachable",
        "invalid-reply": "invalid_response",
        "upgrade": "version_mismatch",
        "no-session": "zellij_session_required",
    }.get(case)
    if refusal is not None:
        dashboard_requests.side_effect = WorkdashControlError(refusal, reason)
    arguments = [str(document)]
    if case != "no-item":
        arguments += ["--target", ISSUE_URL]
    if case == "invalid-host":
        monkeypatch.setenv("WORKDASH_HOST", "not-an-address")

    async def exercise(pilot, app):
        await _wait_viewer(pilot, lambda: reason in _viewer_status(app))
        assert all(not app.screen.active_bindings[key].enabled for key in "cd")
        await pilot.press("c", "d")
        assert reason in _viewer_status(app)
        assert app.query_one(Markdown).source == "# Report"

    assert _run_view(monkeypatch, arguments, exercise) == 0
    assert [c.args[0] for c in dashboard_requests.call_args_list] == asked


def test_view_pr_code_menu_cancels_or_reports_existing_pane(
    document, dashboard_requests, monkeypatch
):
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(pull_request_routes()))
    dashboard_requests.side_effect = [
        {"agents": {"code": ["studio", "editorial"], "analyze": ["analyst"]}},
        {"status": "already_running", "pane_id": "terminal_31"},
    ]

    async def exercise(pilot, app):
        await _wait_viewer(pilot, lambda: app.screen.active_bindings["c"].enabled is True)
        assert "d" not in app.screen.active_bindings
        await pilot.press("d", "c")
        assert _menu_agents(app) == ["studio", "editorial"]
        await pilot.press("escape")
        dashboard_requests.assert_called_once()
        await pilot.press("c", "down", "enter")
        await _wait_viewer(
            pilot, lambda: _viewer_status(app) == "Code already_running: pane terminal_31"
        )

    assert _run_view(monkeypatch, [str(document), "--target", "owner/repo#PR-12"], exercise) == 0
    assert dashboard_requests.call_args_list[1:] == [
        call("code", {"target": "https://github.com/owner/repo/pull/12", "agent": "editorial"})
    ]


def test_code_menu_ignores_a_second_confirm_from_the_same_read_batch(
    document, dashboard_requests, monkeypatch
):
    dashboard_requests.side_effect = [
        {"agents": {"code": ["studio"], "analyze": ["studio"]}},
        {"status": "launched", "pane_id": "terminal_20"},
    ]

    async def exercise(pilot, app):
        await _press_when_offered(pilot, app, "c")
        await _wait_viewer(pilot, lambda: len(app.screen.query(OptionList)) == 1)
        options = app.screen.query_one(OptionList)
        # Two Enter keys read together select the same agent twice, once after the menu is gone.
        options.action_select()
        options.action_select()
        await _wait_viewer(pilot, lambda: "terminal_20" in _viewer_status(app))
        assert not app.screen.query(OptionList)
        assert app.query_one(Markdown).source == "# Report"

    assert _run_view(monkeypatch, [str(document), "--target", ISSUE_URL], exercise) == 0
    assert dashboard_requests.call_args_list[1:] == [
        call("code", {"target": ISSUE_URL, "agent": "studio"})
    ]


def test_presses_read_together_ask_the_failed_discovery_once(
    document, dashboard_requests, monkeypatch
):
    asked = []

    def respond(endpoint, payload=None, **kwargs):
        asked.append(endpoint)
        if endpoint == "show_config":
            if len(asked) == 1:
                raise WorkdashControlError("server_unresponsive", "The server did not answer.")
            return {"agents": {"code": ["studio"], "analyze": ["studio"]}}
        assert endpoint == "code"
        return {"status": "launched", "pane_id": "terminal_21"}

    dashboard_requests.side_effect = respond

    async def exercise(pilot, app):
        await _wait_viewer(pilot, lambda: "did not answer" in _viewer_status(app))
        assert app.screen.active_bindings["c"].enabled
        # Both presses arrive before the discovery worker has read anything.
        app.action_launch("code")
        app.action_launch("code")
        await _wait_viewer(pilot, lambda: len(app.screen.query(OptionList)) == 1)
        # One menu over the document, not two stacked ones.
        assert len(app.screen_stack) == 2
        await pilot.press("enter")
        await _wait_viewer(pilot, lambda: "terminal_21" in _viewer_status(app))

    assert _run_view(monkeypatch, [str(document), "--target", ISSUE_URL], exercise) == 0
    # One discovery, one menu, one launch, however many presses arrived together.
    assert asked == ["show_config", "show_config", "code"]


def test_presses_read_together_open_one_menu(document, dashboard_requests, monkeypatch):
    dashboard_requests.side_effect = [
        {"agents": {"code": ["studio"], "analyze": ["studio"]}},
        {"status": "launched", "pane_id": "terminal_22"},
    ]

    async def exercise(pilot, app):
        await _wait_viewer(pilot, lambda: app.screen.active_bindings["c"].enabled is True)
        # Both presses arrive after the controls were read and before the menu is answered.
        app.action_launch("code")
        app.action_launch("code")
        await _wait_viewer(pilot, lambda: len(app.screen.query(OptionList)) == 1)
        assert len(app.screen_stack) == 2
        await pilot.press("enter")
        await _wait_viewer(pilot, lambda: "terminal_22" in _viewer_status(app))

    assert _run_view(monkeypatch, [str(document), "--target", ISSUE_URL], exercise) == 0
    assert dashboard_requests.call_args_list[1:] == [
        call("code", {"target": ISSUE_URL, "agent": "studio"})
    ]


@pytest.mark.parametrize(
    "final",
    [
        {"status": "completed", "outcome": "Blocked by owner/repo#13."},
        {"status": "failed", "error": "GitHub blocker lookup failed."},
    ],
)
def test_view_dispatch_waits_for_real_first_check(dashboard_requests, monkeypatch, final):
    routes = issue_routes()
    routes["api repos/owner/repo/issues/12/sub_issues"] = []
    monkeypatch.setattr(view.subprocess, "run", fake_gh_view_run(routes))
    dashboard_requests.side_effect = [
        {
            "agents": {
                "code": ["coder", "studio", "editorial"],
                "analyze": ["analyst", "editorial", "studio"],
            }
        },
        {
            "id": "dispatch-1",
            "status": "running",
            "issue_scope": True,
            "initial_check_complete": False,
        },
        {"session": {"id": "dispatch-1", "initial_check_complete": True, **final}},
    ]

    async def exercise(pilot, app):
        # Dispatch waits for the item's first check, while coding is offered at once.
        await _wait_viewer(pilot, lambda: app.screen.active_bindings["d"].enabled is True)
        assert app.screen.active_bindings["c"].enabled
        await pilot.press("d")
        assert _menu_agents(app) == ["studio", "editorial"]
        await pilot.press("enter")
        await _wait_viewer(
            pilot, lambda: _viewer_status(app).startswith("Autodispatch dispatch-1:")
        )
        assert final["status"] in _viewer_status(app)
        assert (final.get("outcome") or final["error"]) in _viewer_status(app)

    assert _run_view(monkeypatch, ["owner/repo#ISSUE-12"], exercise) == 0
    assert dashboard_requests.call_args_list[1:] == [
        call("autodispatch", {"scope": ISSUE_URL, "agent": "studio"}),
        call("autodispatch_status", {"id": "dispatch-1"}),
    ]


def test_view_dispatch_reports_a_session_that_disappears(document, dashboard_requests, monkeypatch):
    dashboard_requests.side_effect = [
        {"agents": {"code": ["studio"], "analyze": ["studio"]}},
        {
            "id": "dispatch-1",
            "status": "running",
            "issue_scope": True,
            "initial_check_complete": False,
        },
        {"session": None},
    ]

    async def exercise(pilot, app):
        await _press_when_offered(pilot, app, "d", "enter")
        await _wait_viewer(
            pilot, lambda: _viewer_status(app) == "Autodispatch session was replaced or removed."
        )
        assert all(app.screen.active_bindings[key].enabled for key in "cd")
        assert app.query_one(Markdown).source == "# Report"

    assert _run_view(monkeypatch, [str(document), "--target", ISSUE_URL], exercise) == 0
    assert [c.args[0] for c in dashboard_requests.call_args_list] == [
        "show_config",
        "autodispatch",
        "autodispatch_status",
    ]


@pytest.mark.parametrize(
    ("configured", "menu", "status"),
    [
        ({"code": ["studio"], "analyze": []}, ["studio"], ""),
        ({"code": [], "analyze": ["studio"]}, [], "No coding agents configured."),
    ],
    ids=["nothing-to-analyze", "nothing-to-code"],
)
def test_viewer_explains_when_no_agent_can_run_a_launch(
    document, dashboard_requests, monkeypatch, configured, menu, status
):
    dashboard_requests.side_effect = [{"agents": configured}]

    async def exercise(pilot, app):
        await _press_when_offered(pilot, app, "c")
        assert [
            str(options.get_option_at_index(index).prompt)
            for options in app.screen.query(OptionList)
            for index in range(options.option_count)
        ] == menu
        assert _viewer_status(app) == status
        await pilot.press("escape", "d")
        await _wait_viewer(
            pilot, lambda: _viewer_status(app) == "No agents configured to both code and analyze."
        )

    assert _run_view(monkeypatch, [str(document), "--target", ISSUE_URL], exercise) == 0
    # No agent could be chosen, so the viewer never asked for a launch.
    assert [c.args[0] for c in dashboard_requests.call_args_list] == ["show_config"]


def test_followed_document_cannot_launch_original_item_but_back_restores_it(
    document, dashboard_requests, monkeypatch
):
    document.write_text("# Report\n\n[Details](details.md)", encoding="utf-8")
    document.with_name("details.md").write_text("# Details", encoding="utf-8")
    dashboard_requests.side_effect = [
        {"agents": {"code": ["studio"], "analyze": []}},
        {"agents": {"code": ["studio"], "analyze": []}},
        {"status": "launched", "pane_id": "terminal_18"},
    ]

    async def exercise(pilot, app):
        await _wait_viewer(pilot, lambda: app.screen.active_bindings["c"].enabled is True)
        await pilot.click(Markdown, offset=(2, 4))
        await _wait_viewer(pilot, lambda: "no GitHub item" in _viewer_status(app))
        assert app.query_one(Markdown).source == "# Details"
        await pilot.press("c", "d")
        dashboard_requests.assert_called_once()
        await pilot.press("b")
        await _wait_viewer(pilot, lambda: app.screen.active_bindings["c"].enabled is True)
        assert app.query_one(Markdown).source == document.read_text()
        await pilot.press("c", "enter")
        await _wait_viewer(pilot, lambda: "terminal_18" in _viewer_status(app))

    assert _run_view(monkeypatch, [str(document), "--target", ISSUE_URL], exercise) == 0
    assert dashboard_requests.call_args_list[2:] == [
        call("code", {"target": ISSUE_URL, "agent": "studio"})
    ]


@pytest.mark.parametrize("replaced", [False, True], ids=["wrong-session", "replaced-server"])
def test_viewer_refuses_launch_into_another_zellij_session(
    document, dashboard_requests, monkeypatch, launching_session, replaced
):
    server_session = "viewer-session" if replaced else "other-session"

    def respond(endpoint, payload=None, **kwargs):
        if endpoint == "info":
            return {"session": server_session}
        assert endpoint == "show_config", "viewer must not send launch requests to another session"
        return {"agents": {"code": ["studio"], "analyze": ["studio"]}}

    dashboard_requests.side_effect = respond

    async def exercise(pilot, app):
        nonlocal server_session
        if replaced:
            await _press_when_offered(pilot, app, "c")
            server_session = "other-session"
            await pilot.press("enter")
        await _wait_viewer(pilot, lambda: "other-session" in _viewer_status(app))
        assert all(not app.screen.active_bindings[key].enabled for key in "cd")
        await pilot.press("c", "d")
        assert app.query_one(Markdown).source == "# Report"

    assert _run_view(monkeypatch, [str(document), "--target", ISSUE_URL], exercise) == 0


@pytest.mark.parametrize("timeout_at", ["info", "code"], ids=["preflight", "launch-reply"])
def test_failed_launch_reports_why_and_can_be_tried_again(
    document, dashboard_requests, monkeypatch, launching_session, timeout_at
):
    session = {"session": "viewer-session"}
    config = {"agents": {"code": ["studio"], "analyze": ["studio"]}}
    timeout = WorkdashControlError("server_unresponsive", "The server did not answer.")
    launched = {"status": "launched", "pane_id": "terminal_19"}
    dashboard_requests.side_effect = [
        session,
        config,
        *([] if timeout_at == "info" else [session]),
        timeout,
        session,
        launched,
    ]
    launch = call("code", {"target": ISSUE_URL, "agent": "studio"})

    async def exercise(pilot, app):
        await _press_when_offered(pilot, app, "c", "enter")
        await _wait_viewer(pilot, lambda: "code failed" in _viewer_status(app))
        assert "The server did not answer." in _viewer_status(app)
        # The server's own message asks for another try, so the keys stay usable.
        assert all(app.screen.active_bindings[key].enabled for key in "cd")
        await pilot.press("c", "enter")
        await _wait_viewer(pilot, lambda: "terminal_19" in _viewer_status(app))
        assert app.query_one(Markdown).source == "# Report"

    assert _run_view(monkeypatch, [str(document), "--target", ISSUE_URL], exercise) == 0
    assert dashboard_requests.call_args_list.count(launch) == 1 + (timeout_at == "code")


def test_slow_server_leaves_launch_actions_to_ask_again_on_the_same_press(
    document, dashboard_requests, monkeypatch, launching_session
):
    slow = WorkdashControlError("server_unresponsive", "The server did not answer.")
    answering = Event()
    asked = []

    def respond(endpoint, payload=None, **kwargs):
        asked.append(endpoint)
        if endpoint == "info":
            if len(asked) == 1:
                raise slow
            return {"session": "viewer-session"}
        assert answering.wait(4)
        return {"agents": {"code": ["studio"], "analyze": ["studio"]}}

    dashboard_requests.side_effect = respond

    async def exercise(pilot, app):
        await _wait_viewer(pilot, lambda: "did not answer" in _viewer_status(app))
        assert app.screen.active_bindings["c"].enabled
        await pilot.press("c")
        try:
            await _wait_viewer(pilot, lambda: "Checking Workdash server..." in _viewer_status(app))
            # A press while the answer is on its way waits for it instead of asking again.
            assert not app.screen.active_bindings["c"].enabled
            await pilot.press("c", "d")
        finally:
            answering.set()
        await _wait_viewer(pilot, lambda: len(app.screen.query(OptionList)) == 1)
        assert _menu_agents(app) == ["studio"]
        await pilot.press("escape")

    assert _run_view(monkeypatch, [str(document), "--target", ISSUE_URL], exercise) == 0
    # The press asked the failed discovery again and opened the menu with its answer.
    assert asked.count("info") == 2 and asked.count("show_config") == 1


def test_viewer_reports_launch_result_after_following_a_link(
    document, dashboard_requests, monkeypatch
):
    document.write_text("# Report\n\n[Details](details.md)")
    document.with_name("details.md").write_text("# Details")
    monkeypatch.setattr(view, "load_config", WorkdashConfig)
    release = Event()

    def respond(endpoint, payload=None, **kwargs):
        if endpoint == "show_config":
            return {"agents": {"code": ["studio"], "analyze": ["studio"]}}
        assert endpoint == "autodispatch"
        assert payload == {"scope": ISSUE_URL, "agent": "studio"}
        assert release.wait(4)
        return {"id": "dispatch-1", "status": "running"}

    dashboard_requests.side_effect = respond

    async def exercise(pilot, app):
        try:
            await _press_when_offered(pilot, app, "d", "enter")
            await pilot.click(Markdown, offset=(2, 4))
            await _wait_viewer(pilot, lambda: app.query_one(Markdown).source == "# Details")
        finally:
            release.set()
        await _wait_viewer(
            pilot,
            lambda: any(
                "Autodispatch dispatch-1: running" in toast.render().plain
                for toast in app.query("Toast")
            ),
        )
        assert "no GitHub item" in _viewer_status(app)

    assert _run_view(monkeypatch, [str(document), "--target", ISSUE_URL], exercise) == 0
