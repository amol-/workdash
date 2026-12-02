import re
import runpy
import shutil
import sys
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
        "```sh\nworkdash --version\n```\n"
    )
    (site / "news/2026-03-05-zulu-update.md").write_text("An earlier update.\n")
    script = site / "generate.py"
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(sys, "argv", [str(script), "--news", "--work", str(tmp_path / "no-tools")])
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(script), run_name="__main__")
    assert result.value.code == 0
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
