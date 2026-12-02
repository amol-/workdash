import importlib
import json
import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import unquote, urlsplit

import pytest
from capture.zellij_teardown import ZellijTeardownError

ROOT = Path(__file__).resolve().parents[2]
SITE = ROOT / "site"


@pytest.mark.parametrize(
    ("page", "title", "description"),
    [
        (
            "index",
            "workdash — your work and your agents, together",
            "Coordinate your work and your agents' work in a development environment you own. "
            "Share tasks, context, and terminal panes. Keep your choice of tools.",
        ),
        (
            "work",
            "Your work — workdash",
            "See what is waiting, read documents, analyze work items, and code alongside your "
            "chosen agent in the same worktree.",
        ),
        (
            "review",
            "Review pull requests together — workdash",
            "Find your review requests, understand the change, and inspect an agent's findings "
            "before you decide.",
        ),
        (
            "agentic",
            "Supervise your dispatch loop — workdash",
            "Delegate ready issues to your agent in a worktree. Supervise implementation, review "
            "and optional merging from the dashboard, and join the pane when you need.",
        ),
        (
            "control",
            "Automation through the CLI — workdash",
            "Use the workdash CLI to let agents and scripts inspect your work, read live panes, "
            "and send input while you keep visibility.",
        ),
    ],
    ids=["index", "work", "review", "agentic", "control"],
)
def test_social_preview_metadata(page, title, description):
    parsed = _SitePage()
    parsed.feed((SITE / f"{page}.html").read_text())
    base = "https://alessandro.molina.fyi/workdash/"
    image = base + "img/og-card.png"
    assert (
        parsed.metadata.items()
        >= {
            "og:title": title,
            "og:description": description,
            "og:type": "website",
            "og:url": base + (f"{page}.html" if page != "index" else ""),
            "og:image": image,
            "og:image:width": "967",
            "og:image:height": "520",
            "og:image:alt": "workdash dashboard showing GitHub issues and pull requests",
            "twitter:card": "summary_large_image",
            "twitter:title": title,
            "twitter:description": description,
            "twitter:image": image,
        }.items()
    )


def test_published_pages_have_navigation_and_resolving_local_references():
    pages = {}
    for page in sorted(SITE.glob("*.html")):
        parsed = _SitePage()
        parsed.feed(page.read_text())
        pages[page] = parsed

    repository = "https://github.com/amol-/workdash"
    for page, parsed in pages.items():
        destinations = [attrs.get("href") for attrs, _ in parsed.navigation]
        assert set(destinations) >= {
            "work.html",
            "review.html",
            "agentic.html",
            "control.html",
            "news.html",
            "index.html#install",
            repository,
        }, page.name
        index = destinations.index(repository)
        assert index == destinations.index("index.html#install") + 1, page.name
        attrs, svg_count = parsed.navigation[index]
        assert attrs.get("aria-label") == "workdash on GitHub", page.name
        assert svg_count == 1, page.name

        for link in parsed.links:
            url = urlsplit(link)
            if url.scheme or url.netloc:
                continue
            target = (page.parent / unquote(url.path)).resolve() if url.path else page
            assert target.is_file(), f"{page.name}: {link}"
            if url.fragment:
                assert target in pages and unquote(url.fragment) in pages[target].ids, (
                    f"{page.name}: {link}"
                )


def test_homepage_quickstart():
    homepage = (SITE / "index.html").read_text()
    before_tour = homepage[: homepage.index('id="what"')]
    quickstart = re.search(r'<div\b[^>]*\bid="install"[^>]*>(.*?)</div>', before_tour, re.S)
    assert quickstart
    code_blocks = re.findall(r"<pre><code>(.*?)</code></pre>", quickstart[1], re.S)
    assert [block.strip().splitlines() for block in code_blocks] == [
        ["uv tool install workdash", "workdash"]
    ]
    assert "--configure" not in quickstart[1]
    assert re.search(r"setup wizard.*installs missing .*GitHub CLI.*Zellij", homepage)
    assert re.search(
        r"<p>[^<]*Upgrading from a previous version[^<]*<code>workdash --configure</code>",
        before_tour[quickstart.end() :],
    )


def test_site_check_reports_six_pages_without_changing_images(site_copy, monkeypatch, capsys):
    shutil.copyfile(site_copy / "work.html", site_copy / "extra.html")
    images = site_copy / "img"
    before = {p: p.read_bytes() for p in images.iterdir() if p.is_file()}
    assert _run_site_command(site_copy, monkeypatch, "--check") == 0
    assert "Checked 6 pages:" in capsys.readouterr().out
    assert {p: p.read_bytes() for p in images.iterdir() if p.is_file()} == before


@pytest.mark.parametrize("image", ["dashboard.gif", "og-card.png"])
def test_site_check_reports_broken_images(site_copy, monkeypatch, capsys, image):
    (site_copy / "img" / image).unlink()
    assert _run_site_command(site_copy, monkeypatch, "--check") != 0
    assert f"img/{image}" in capsys.readouterr().out


def test_site_check_reports_missing_navigation_and_metadata(site_copy, monkeypatch, capsys):
    page = site_copy / "index.html"
    page.write_text(
        page.read_text()
        .replace('href="review.html"', 'href="work.html"')
        .replace('property="og:type"', 'property="not-og-type"')
    )
    assert _run_site_command(site_copy, monkeypatch, "--check") != 0
    output = capsys.readouterr().out
    assert "missing navigation link review.html" in output
    assert "missing og:type" in output


def test_site_check_validates_generated_news(news_site, monkeypatch, capsys):
    post = news_site / "news-2026-04-04-example.html"
    assert _run_site_command(news_site, monkeypatch, "--check") == 0
    assert "Checked 7 pages:" in capsys.readouterr().out
    post.write_text(
        post.read_text().replace('href="work.html#analyze"', 'href="work.html#missing"')
    )
    assert _run_site_command(news_site, monkeypatch, "--check") != 0
    assert f"{post.name}: invalid link work.html#missing" in capsys.readouterr().out
    post.unlink()
    assert _run_site_command(news_site, monkeypatch, "--check") != 0
    assert f"{post.name}: missing page" in capsys.readouterr().out
    assert not post.exists()


def test_site_staging(tmp_path, news_site):
    source = news_site
    (tmp_path / "site" / "notes.md").write_text("not for publication")
    (tmp_path / "site" / "capture.png").write_bytes(b"not for publication")
    (tmp_path / "site" / "capture").mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=tmp_path / "site" / "capture", delete=False
    ) as f:
        f.write("not for publication")
    workflow = (ROOT / ".github/workflows/pages.yml").read_text()
    stage = re.search(
        r"(?ms)^      - name: Stage site\n        run: \|\n(.*?)(?=^      - )", workflow
    )
    upload = re.search(
        r"(?ms)^      - name: Upload site artifact\n.*?^          path: (\S+)", workflow
    )
    assert stage and upload
    subprocess.run(textwrap.dedent(stage.group(1)), shell=True, cwd=tmp_path, check=True)
    published_site = tmp_path / upload.group(1)
    assert {p.name for p in published_site.glob("*.html")} >= {
        "index.html",
        "work.html",
        "review.html",
        "agentic.html",
        "control.html",
        "news.html",
        "news-2026-04-04-example.html",
    }
    for page in source.glob("*.html"):
        assert (published_site / page.name).read_bytes() == page.read_bytes()
    assert (published_site / "style.css").read_bytes() == (source / "style.css").read_bytes()
    for image in (source / "img").rglob("*"):
        if image.is_file():
            assert (published_site / image.relative_to(source)).read_bytes() == image.read_bytes()
    assert not (published_site / "notes.md").exists()
    assert not (published_site / "news").exists()
    assert not (published_site / "capture.png").exists()
    assert not (published_site / "capture").exists()
    assert "uv tool install workdash" in (published_site / "index.html").read_text()
    assert "workdash list --json" in (published_site / "control.html").read_text()


def test_vibe_capture_launch_drops_prompt_and_caller_api_key(tmp_path, monkeypatch):
    from workdash import agent_execution
    from workdash.config import load_config

    vibe = tmp_path / "vibe"
    vibe.write_text('#!/bin/sh\nprintf \'%s\\n\' "${MISTRAL_API_KEY-unset}" "$@"\n')
    vibe.chmod(0o755)
    (tmp_path / "zellij").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.syspath_prepend(str(SITE))
    world = importlib.import_module("capture.world")

    def setup_command(args, **kwargs):
        if args[:2] == ["git", "clone"]:
            Path(args[-1]).mkdir()
        return subprocess.CompletedProcess(args, 0, stdout="")

    with monkeypatch.context() as setup:
        setup.setattr(world.subprocess, "run", setup_command)
        env = world.build(ROOT, tmp_path / "capture", shot="vibe-session")

    config = load_config(Path(env["HOME"]) / ".config/workdash/config.json")
    monkeypatch.setenv("SHELL", env["SHELL"])
    env["MISTRAL_API_KEY"] = "sentinel-caller-key"

    def launch_pane(cwd, command, **kwargs):
        return subprocess.check_output(command, cwd=cwd, env=env, text=True, timeout=5)

    monkeypatch.setattr(agent_execution.launcher.zellij, "launch_pane", launch_pane)
    output = agent_execution.executor.launch(
        env["HOME"], "sentinel initial prompt", config.code_agent_launch_command_tokens("vibe")
    )
    assert output.splitlines() == ["unset", "--trust"]


@pytest.mark.parametrize("keep_work", [False, True])
def test_capture_scratch_with_read_only_files(site_copy, tmp_path, monkeypatch, capsys, keep_work):
    monkeypatch.syspath_prepend(str(SITE))
    generate = importlib.import_module("generate")
    monkeypatch.setattr(generate, "__file__", str(site_copy / "generate.py"))
    (tmp_path / "agg-1.5.0").touch()
    (tmp_path / "fonts").mkdir()
    (tmp_path / "fonts/NotoEmoji.ttf").touch()
    argv = ["generate.py", "viewer", "--work", str(tmp_path)]
    if keep_work:
        argv.append("--keep-work")
    monkeypatch.setattr(sys, "argv", argv)

    def build(root, work, *, shot):
        plugin = work / "plugin"
        plugin.mkdir(parents=True)
        (plugin / "manifest").write_text("demo plugin")
        plugin.chmod(0o500)
        return {}

    monkeypatch.setattr(generate, "build", build)
    for name in ("capture", "validate_capture", "render"):
        monkeypatch.setattr(generate, name, MagicMock())

    assert generate.main() == 0
    scratch = list(tmp_path.glob("tmp*"))
    if keep_work:
        (work,) = scratch
        assert f"Scratch: {work}" in capsys.readouterr().out
        assert (work / "viewer/plugin/manifest").read_text() == "demo plugin"
    else:
        assert not scratch


def test_capture_github_stub_rejects_unknown_calls(tmp_path):
    gh = SITE / "capture/gh"
    env = {**os.environ, "HOME": str(tmp_path)}
    for args in (
        ["api", "unsupported"],
        ["search", "prs", "--author", "someone-else"],
        [
            "api",
            "graphql",
            "-f",
            'query={ repository(owner: "other", name: "project") { issueOrPullRequest(number: 42) { title } } }',
        ],
        [
            "api",
            "graphql",
            "-f",
            'query={ p0: repository(owner: "demo", name: "project") { pullRequest(number: 999) { reviewDecision } } }',
        ],
    ):
        unknown = subprocess.run(
            [sys.executable, str(gh), *args], env=env, capture_output=True, text=True
        )
        assert unknown.returncode != 0
        assert shlex.join(args) in unknown.stderr


@pytest.mark.parametrize("capture_fails", [False, True])
def test_capture_preserves_failure_when_configuration_changes(tmp_path, monkeypatch, capture_fails):
    source = SITE
    monkeypatch.syspath_prepend(str(source))
    generate = importlib.import_module("generate")
    (tmp_path / "agg-1.5.0").touch()
    (tmp_path / "fonts").mkdir()
    (tmp_path / "fonts/NotoEmoji.ttf").touch()
    monkeypatch.setattr(sys, "argv", ["generate.py", "dashboard", "--work", str(tmp_path)])
    monkeypatch.setattr(
        generate, "config_snapshot", MagicMock(side_effect=[{}, {"changed": "hash"}])
    )
    monkeypatch.setattr(generate, "build", MagicMock(return_value={}))
    monkeypatch.setattr(
        generate,
        "capture",
        MagicMock(side_effect=ValueError("capture failed") if capture_fails else None),
    )
    monkeypatch.setattr(generate, "render", MagicMock())
    monkeypatch.setattr(generate, "validate_capture", MagicMock(), raising=False)
    error = ValueError if capture_fails else RuntimeError
    message = "capture failed" if capture_fails else "Real workdash configuration changed"
    with pytest.raises(error, match=message):
        generate.main()
    assert not list(tmp_path.glob("tmp*"))


def test_capture_keeps_scratch_when_zellij_teardown_cannot_be_verified(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.syspath_prepend(str(SITE))
    generate = importlib.import_module("generate")
    (tmp_path / "agg-1.5.0").touch()
    (tmp_path / "fonts").mkdir()
    (tmp_path / "fonts/NotoEmoji.ttf").touch()
    monkeypatch.setattr(sys, "argv", ["generate.py", "dashboard", "--work", str(tmp_path)])
    monkeypatch.setattr(generate, "config_snapshot", MagicMock(return_value={}))

    def build(root, work, *, shot):
        sockets = work.parent / "sockets"
        sockets.mkdir()
        return {"ZELLIJ_SOCKET_DIR": str(sockets)}

    def capture(env, size, steps, output):
        raise ZellijTeardownError(f"Cannot verify Zellij teardown in {env['ZELLIJ_SOCKET_DIR']}")

    monkeypatch.setattr(generate, "build", build)
    monkeypatch.setattr(generate, "capture", capture)
    with pytest.raises(ZellijTeardownError, match="Cannot verify Zellij teardown"):
        generate.main()

    prefix = "Scratch kept: "
    output = capsys.readouterr().err.strip()
    assert output.startswith(prefix)
    scratch = Path(output.removeprefix(prefix))
    assert scratch.parent == tmp_path
    assert (scratch / "sockets").is_dir()


def test_capture_world_dashboard_legend(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from workdash.backend import WorkdashBackend
    from workdash.config import WorkdashConfig
    from workdash.included_items import IncludedItemsStore
    from workdash.models import WorkItemKind, ci_status_symbol

    source = SITE / "capture"
    for name in ("gh", "fixtures.json"):
        shutil.copy2(source / name, tmp_path / name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    backend = WorkdashBackend(
        config=WorkdashConfig(
            github_username="demo", repositories=("demo/project",), todo_repository="demo/todos"
        ),
        cache_root=tmp_path / "cache",
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
    )
    items, _ = backend.load_items()
    assert len(items) == 6
    assert max(items, key=lambda item: item.updated_at).number == 42
    authored = next(item for item in items if item.kind == WorkItemKind.AUTHORED_PR)
    assert ci_status_symbol(authored.ci_state, authored.review_decision, False) == (
        ("✓", "green"),
        ("✓", "green"),
    )
    assert any(item.kind == WorkItemKind.REVIEW_REQUESTED_PR for item in items)
    assert any(item.repo == "demo/todos" for item in items)
    assert any(item.kind == WorkItemKind.ASSIGNED_ISSUE for item in items)
    assert any(item.has_sub_issues and item.sub_issue_total == 2 for item in items)
    assert all(
        0 <= (datetime.now(UTC) - item.updated_at).total_seconds() < 7 * 86400 for item in items
    )
    again, _ = backend.load_items()
    assert [item.updated_at for item in again] == [item.updated_at for item in items]
    assert not (tmp_path / "gh-errors.log").exists()


@pytest.mark.parametrize(
    ("shot", "text", "missing"),
    [
        ("dashboard", "PR 51 ✓✓ RV 52 TD 7 IS 42", "Coordinate workspace rollout"),
        (
            "dashboard",
            "✓✓PR 51 RV 52 TD 7 IS 44 IS 42 Coordinate workspace rollout",
            "native sub-issue title highlight",
        ),
        ("analyze-dialog", "(1) Analyze with claude", "(a) Open analysis"),
        ("viewer", "Loaded 6 item(s).", "Make it easier to pick up work together."),
        (
            "vibe-session",
            "IS 42 (1) vibe code_demo_project_42 Launched vibe for issue demo/project#42.",
            "Mistral Vibe",
        ),
        (
            "analyze-dialog",
            "(1) Analyze with claude (a) Open analysis \ue0b0",
            "unsupported terminal glyphs",
        ),
    ],
)
def test_capture_rejects_missing_claimed_content(tmp_path, monkeypatch, shot, text, missing):
    if shot == "vibe-session":
        (tmp_path / "vibe").symlink_to(sys.executable)
        monkeypatch.setenv("PATH", str(tmp_path))
    source = SITE
    monkeypatch.syspath_prepend(str(source))
    generate = importlib.import_module("generate")
    (tmp_path / "agg-1.5.0").touch()
    (tmp_path / "fonts").mkdir()
    (tmp_path / "fonts/NotoEmoji.ttf").touch()
    monkeypatch.setattr(sys, "argv", ["generate.py", shot, "--work", str(tmp_path)])
    monkeypatch.setattr(generate, "build", MagicMock(return_value={}))

    def capture(env, size, steps, output):
        output.write_text(json.dumps({"version": 2}) + "\n" + json.dumps([0, "o", text]) + "\n")

    monkeypatch.setattr(generate, "capture", capture)
    renderer = MagicMock()
    monkeypatch.setattr(generate, "render", renderer)
    with pytest.raises(RuntimeError, match=f"{shot}.*{re.escape(missing)}"):
        generate.main()
    renderer.assert_not_called()


@pytest.fixture
def site_copy(tmp_path, monkeypatch):
    site = shutil.copytree(
        SITE,
        tmp_path / "site",
        ignore=shutil.ignore_patterns("__pycache__", "*.md", "news.html", "news-*.html"),
    )
    assert _run_site_command(site, monkeypatch, "--news") == 0
    return site


@pytest.fixture
def news_site(site_copy, monkeypatch):
    (site_copy / "news/2026-04-04-example.md").write_text("See the [guide](work.html#analyze).\n")
    assert _run_site_command(site_copy, monkeypatch, "--news") == 0
    return site_copy


def _run_site_command(site, monkeypatch, mode):
    script = site / "generate.py"
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(sys, "argv", [str(script), mode])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(script), run_name="__main__")
    return exit_info.value.code


class _SitePage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.metadata = {}
        self.ids = set()
        self.links = []
        self.navigation = []
        self.in_nav = False
        self.in_nav_link = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.add(attrs["id"])
        for name in ("href", "src", "data-full"):
            if attrs.get(name):
                self.links.append(attrs[name])
        if tag == "meta" and "content" in attrs:
            self.metadata[attrs.get("property", attrs.get("name"))] = attrs["content"]
        if tag == "nav":
            self.in_nav = True
        elif self.in_nav and tag == "a":
            self.navigation.append((attrs, 0))
            self.in_nav_link = True
        elif tag == "svg" and self.in_nav_link:
            link, count = self.navigation[-1]
            self.navigation[-1] = (link, count + 1)

    def handle_endtag(self, tag):
        if tag == "a":
            self.in_nav_link = False
        elif tag == "nav":
            self.in_nav = False
            self.in_nav_link = False
