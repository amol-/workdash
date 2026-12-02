import os
import re
import runpy
import shutil
import subprocess
import sys
from html import escape
from pathlib import Path

import pytest
from pytest_bdd import given, then, when

SITE = Path(__file__).resolve().parents[3] / "site"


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
