import importlib
import os
import re
import runpy
import shutil
import subprocess
import sys
from html import escape
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pytest_bdd import given, parsers, then, when

SITE = Path(__file__).resolve().parents[3] / "site"
LATEST_POST = "news-2026-04-04-alpha-update.html"
LATEST_SOURCE = "news/2026-04-04-alpha-update.md"


@given("the Workdash website has published news on multiple dates", target_fixture="news_site")
def published_news(tmp_path, monkeypatch):
    site = shutil.copytree(
        SITE,
        tmp_path / "site",
        ignore=shutil.ignore_patterns("__pycache__", "*.md", "news.html", "news-*.html"),
    )
    (site / "news/2026-04-04-alpha-update.md").write_text(
        "The **latest** update & tips.\n\n## Details\n\nRead the [guide](work.html).\n\n"
        "```sh\nworkdash --version\n```\n\n![Dashboard](img/dashboard.gif)\n"
    )
    (site / "news/2026-03-05-zulu-update.md").write_text("An earlier update.\n")
    assert _run_site_command(site, monkeypatch, "--news", "--work", str(tmp_path / "no-tools")) == 0
    return site


@when("a visitor opens News from the main navigation", target_fixture="news_index")
def open_news(news_site):
    home = (news_site / "index.html").read_text()
    nav = re.search(r"<nav\b[^>]*>(.*?)</nav>", home, re.S)[1]
    link = re.search(r'<a href="([^"]+)">News</a>', nav)[1]
    return (news_site / link).read_text()


@then("they see dated excerpts with the newest news first")
def dated_excerpts(news_index):
    assert re.findall(r'<time datetime="([^"]+)">', news_index) == ["2026-04-04", "2026-03-05"]
    assert re.search(
        r"Alpha update.*The latest update &amp; tips\..*Zulu update.*An earlier update",
        news_index,
        re.S,
    )
    assert "workdash --version" not in news_index


@when("they follow a post's link", target_fixture="news_post")
def follow_post(news_site, news_index):
    link = re.search(r'<a href="([^"]+)">Alpha update</a>', news_index)[1]
    return (news_site / link).read_text()


@then("they can read the complete post")
def complete_post(news_post):
    assert "<h1>Alpha update</h1>" in news_post
    assert "The <strong>latest</strong> update &amp; tips." in news_post
    assert '<a href="work.html">guide</a>' in news_post
    assert '<pre><code class="language-sh">workdash --version' in news_post


@given("a generated news post is missing its link on the News page")
def stale_news_index(news_site):
    index = news_site / "news.html"
    link = '<a href="news-2026-04-04-alpha-update.html">Alpha update</a>'
    original = index.read_text()
    assert link in original
    index.write_text(original.replace(link, "Alpha update"))


@when("a contributor checks the website before submitting it", target_fixture="news_check")
def check_news(news_site, monkeypatch, capsys):
    before = {path: path.read_bytes() for path in news_site.glob("*.html")}
    exit_code = _run_site_command(news_site, monkeypatch, "--check")
    assert {path: path.read_bytes() for path in news_site.glob("*.html")} == before
    return exit_code, capsys.readouterr().out


@then("the check fails and names the missing post link without changing the site")
def check_rejects_stale_news(news_check):
    exit_code, output = news_check
    assert exit_code != 0
    assert "news.html: missing post link news-2026-04-04-alpha-update.html" in output


@given(parsers.parse("a contributor corrects the {part} of a news source"), target_fixture="edit")
def correct_source(news_site, part):
    source = news_site / LATEST_SOURCE
    before, after = {
        "opening paragraph": ("tips.", "shortcuts."),
        "post body": ("Read the", "Open the"),
    }[part]
    text = source.read_text()
    assert before in text
    source.write_text(text.replace(before, after))
    return part, after


@then("the check reports stale news without changing the site")
def check_rejects_source_edit(news_check, edit):
    exit_code, output = news_check
    part, _ = edit
    assert exit_code != 0
    assert f"{LATEST_POST}: out of date" in output
    assert ("news.html: out of date" in output) == (part == "opening paragraph")
    assert "--news" in output


@when("the contributor regenerates the news pages")
def regenerate_news(news_site, monkeypatch):
    assert _run_site_command(news_site, monkeypatch, "--news") == 0


@then("the website passes the check and shows the correction")
def regenerated_news(news_site, monkeypatch, edit):
    assert _run_site_command(news_site, monkeypatch, "--check") == 0
    part, correction = edit
    assert correction in (news_site / LATEST_POST).read_text()
    if part == "opening paragraph":
        assert correction in (news_site / "news.html").read_text()


@given("a contributor points a post at a dashboard image in the news source folder")
def link_unpublished_image(news_site):
    shutil.copyfile(news_site / "img/dashboard.gif", news_site / "news/dashboard.gif")
    source = news_site / LATEST_SOURCE
    source.write_text(source.read_text().replace("img/dashboard.gif", "news/dashboard.gif"))


@when("the contributor builds and checks the news", target_fixture="news_commands")
def build_and_check_news(news_site, monkeypatch, capsys):
    results = {}
    for mode in ("--news", "--check"):
        code = _run_site_command(news_site, monkeypatch, mode)
        results[mode] = code, capsys.readouterr().out
    return results


@then("both commands reject the reference to the unpublished image")
def reject_unpublished_image(news_commands):
    for mode, (code, output) in news_commands.items():
        assert code != 0, mode
        assert f"{LATEST_POST}: invalid link news/dashboard.gif" in output


@when("the contributor points the post back at img/dashboard.gif")
def link_published_image(news_site):
    source = news_site / LATEST_SOURCE
    source.write_text(source.read_text().replace("news/dashboard.gif", "img/dashboard.gif"))


@then("both commands accept the reference")
def accept_published_image(news_site, monkeypatch):
    for mode in ("--news", "--check"):
        assert _run_site_command(news_site, monkeypatch, mode) == 0, mode


@given("Mistral Vibe is not on PATH")
def no_vibe(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))


@given("an incompatible Mistral Vibe is on PATH")
def incompatible_vibe(tmp_path, monkeypatch):
    vibe = tmp_path / "vibe"
    vibe.write_text('#!/bin/sh\n: > "$0.invoked"\nexit 1\n')
    vibe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))


@when(
    "the contributor runs the full website build with the screenshot renderer installed",
    target_fixture="full_build",
)
def build_full_site(news_site, tmp_path, monkeypatch, capsys):
    (tmp_path / "agg-1.5.0").touch()
    (tmp_path / "fonts").mkdir()
    (tmp_path / "fonts/NotoEmoji.ttf").touch()
    monkeypatch.syspath_prepend(str(SITE))
    generate = importlib.import_module("generate")
    monkeypatch.setattr(generate, "__file__", str(news_site / "generate.py"))
    monkeypatch.setattr(sys, "argv", ["generate.py", "--work", str(tmp_path)])

    def build(root, work, *, shot):
        assert shot != "vibe-session", "The full build must not set up a Vibe capture"
        return {}

    def render(python, renderer, cast, output, animated, card):
        output.write_bytes(b"refreshed screenshot")
        if card:
            card.write_bytes(b"refreshed screenshot")

    monkeypatch.setattr(generate, "build", build)
    monkeypatch.setattr(generate, "capture", MagicMock())
    monkeypatch.setattr(generate, "validate_capture", MagicMock())
    monkeypatch.setattr(generate, "render", render)

    images = news_site / "img"
    before = (images / "vibe-session.gif").read_bytes()
    capsys.readouterr()
    assert generate.main() == 0
    return before, capsys.readouterr().out, generate.SHOTS.keys() - {"vibe-session", "og-card"}


@then("the build reports that the Vibe capture is opt-in and keeps the existing Vibe GIF")
def only_vibe_skipped(full_build, news_site, tmp_path):
    before, output, _ = full_build
    assert "Skipping vibe-session: capture is opt-in" in output
    assert "Checked 8 pages:" in output
    assert (news_site / "img/vibe-session.gif").read_bytes() == before
    assert not (tmp_path / "vibe.invoked").exists()


@then("the other screenshots are regenerated")
def other_screenshots_regenerated(full_build, news_site):
    _, _, shots = full_build
    images = news_site / "img"
    for shot in shots:
        assert (images / f"{shot}.gif").read_bytes() == b"refreshed screenshot"
    assert (images / "og-card.png").read_bytes() == b"refreshed screenshot"


@when("a contributor requests only the vibe-session capture", target_fixture="vibe_request")
def request_vibe(tmp_path, monkeypatch, capsys):
    code = _run_site_command(SITE, monkeypatch, "vibe-session", "--work", str(tmp_path))
    return code, capsys.readouterr().err


@then("the command fails and tells them that Mistral Vibe is required on PATH")
def vibe_required(vibe_request):
    code, error = vibe_request
    assert code == 2
    assert "error: vibe-session requires Mistral Vibe on PATH" in error


@when("a visitor opens a news post with a wide image at 390 pixels", target_fixture="phone_view")
def open_post_on_phone(news_site, tmp_path):
    browser = (
        os.environ.get("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
    )
    assert browser, "Chromium is required (set CHROME_BIN)"
    post = escape((news_site / "news-2026-04-04-alpha-update.html").read_text(), quote=True)
    preview = news_site / "preview.html"
    preview.write_text(
        f'<!doctype html><iframe width="390" height="800" srcdoc="{post}" '
        'onload="check(this.contentDocument)"></iframe>'
        """<script>
        function check(doc) {
            const img = doc.querySelector('img[alt="Dashboard"]');
            const width = doc.documentElement.clientWidth;
            const fits = width === 390 && doc.documentElement.scrollWidth === width &&
                img.naturalWidth > width && img.width === img.parentElement.clientWidth &&
                Math.abs(img.height - img.width * img.naturalHeight / img.naturalWidth) < 1;
            document.body.dataset.imageFits = fits;
        }
        </script>"""
    )
    return subprocess.run(
        [
            browser,
            "--headless",
            "--no-sandbox",
            "--hide-scrollbars",
            f"--user-data-dir={tmp_path / 'chrome'}",
            "--dump-dom",
            preview.as_uri(),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout


@then("they can see the full image without distortion or horizontal scrolling")
def image_fits_phone(phone_view):
    assert 'data-image-fits="true"' in phone_view


def _run_site_command(site, monkeypatch, *args):
    script = site / "generate.py"
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(sys, "argv", [str(script), *args])
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(script), run_name="__main__")
    return result.value.code
