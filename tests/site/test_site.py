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
from html import escape
from html.parser import HTMLParser
from io import BytesIO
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
        (
            "knowledge",
            "Shared knowledge — workdash",
            "Read agent analyses in Joplin, leave notes for the next coding session, and share "
            "repository knowledge in both directions.",
        ),
    ],
    ids=["index", "work", "review", "agentic", "control", "knowledge"],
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
            "knowledge.html",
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


def test_homepage_why_workdash_link_explains_the_workflow():
    homepage = (SITE / "index.html").read_text()
    link = re.search(r'<a\b[^>]*href="([^"]+)"[^>]*>\s*Why Workdash\b', homepage)
    assert link
    article = (SITE / link[1]).read_text()
    assert "GitHub as the source of truth for tracked work" in article
    assert "open an agent in a dedicated checkout" in article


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


def test_site_check_reports_seven_pages_without_changing_images(site_copy, monkeypatch, capsys):
    shutil.copyfile(site_copy / "work.html", site_copy / "extra.html")
    images = site_copy / "img"
    before = {p: p.read_bytes() for p in images.iterdir() if p.is_file()}
    assert _run_site_command(site_copy, monkeypatch, "--check") == 0
    assert "Checked 7 pages:" in capsys.readouterr().out
    assert {p: p.read_bytes() for p in images.iterdir() if p.is_file()} == before


@pytest.mark.parametrize("image", ["dashboard.gif", "og-card.png"])
def test_site_check_reports_broken_images(site_copy, monkeypatch, capsys, image):
    (site_copy / "img" / image).unlink()
    assert _run_site_command(site_copy, monkeypatch, "--check") != 0
    assert f"img/{image}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("page_name", "reference"),
    [
        ("work.html", 'src="img/viewer.gif"'),
        ("work.html", 'data-full="img/viewer.gif"'),
        ("work.html", 'src="img/analysis-viewer.gif"'),
        ("work.html", 'href="img/analysis-viewer.gif"'),
        ("agentic.html", 'srcset="img/loop.gif"'),
        ("agentic.html", 'href="img/loop.gif"'),
        ("agentic.html", 'src="img/dashboard-progress.gif"'),
    ],
)
def test_site_check_rejects_wrong_demo_reference(
    site_copy, monkeypatch, capsys, page_name, reference
):
    page = site_copy / page_name
    asset = reference.split('"')[1]
    page.write_text(
        page.read_text().replace(reference, reference.replace(asset, "img/dashboard.gif"), 1)
    )
    capsys.readouterr()
    assert _run_site_command(site_copy, monkeypatch, "--check") == 1
    output = capsys.readouterr().out
    assert f"{page_name}#" in output
    assert reference in output


@pytest.mark.parametrize("name", ["viewer", "analysis-viewer", "loop", "dashboard-progress"])
def test_site_check_rejects_replaced_demo_gif(site_copy, monkeypatch, capsys, name):
    image = site_copy / "img" / f"{name}.gif"
    shutil.copyfile(site_copy / "img/dashboard.gif", image)
    capsys.readouterr()
    assert _run_site_command(site_copy, monkeypatch, "--check") == 1
    assert f"img/{name}.gif: capture digest mismatch" in capsys.readouterr().out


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
    assert "Checked 8 pages:" in capsys.readouterr().out
    post.write_text(
        post.read_text().replace('href="work.html#analyze"', 'href="work.html#missing"')
    )
    assert _run_site_command(news_site, monkeypatch, "--check") != 0
    assert f"{post.name}: invalid link work.html#missing" in capsys.readouterr().out
    post.unlink()
    assert _run_site_command(news_site, monkeypatch, "--check") != 0
    assert f"{post.name}: missing page" in capsys.readouterr().out
    assert not post.exists()


@pytest.fixture
def dated_news_site(site_copy, monkeypatch):
    (site_copy / "news/2026-04-04-alpha-update.md").write_text(
        "The **latest** update & tips.\n\n## Details\n\nRead the [guide](work.html).\n\n"
        "```sh\nworkdash --version\n```\n\n![Dashboard](img/dashboard.gif)\n"
    )
    (site_copy / "news/2026-03-05-zulu-update.md").write_text("An earlier update.\n")
    assert _run_site_command(site_copy, monkeypatch, "--news") == 0
    return site_copy


def test_news_index_lists_dated_excerpts_newest_first(dated_news_site):
    index = (dated_news_site / "news.html").read_text()
    assert re.findall(r'<time datetime="([^"]+)">', index) == ["2026-04-04", "2026-03-05"]
    assert re.search(
        r"Alpha update.*The latest update &amp; tips\..*Zulu update.*An earlier update",
        index,
        re.S,
    )
    assert "workdash --version" not in index
    link = re.search(r'<a href="([^"]+)">Alpha update</a>', index)[1]
    post = (dated_news_site / link).read_text()
    assert "<h1>Alpha update</h1>" in post
    assert "The <strong>latest</strong> update &amp; tips." in post
    assert '<a href="work.html">guide</a>' in post
    assert '<pre><code class="language-sh">workdash --version' in post


def test_check_names_missing_post_link_without_changing_site(dated_news_site, monkeypatch, capsys):
    index = dated_news_site / "news.html"
    link = '<a href="news-2026-04-04-alpha-update.html">Alpha update</a>'
    original = index.read_text()
    assert link in original
    index.write_text(original.replace(link, "Alpha update"))
    before = {path: path.read_bytes() for path in dated_news_site.glob("*.html")}
    assert _run_site_command(dated_news_site, monkeypatch, "--check") != 0
    output = capsys.readouterr().out
    assert "news.html: missing post link news-2026-04-04-alpha-update.html" in output
    assert {path: path.read_bytes() for path in dated_news_site.glob("*.html")} == before


@pytest.mark.parametrize(
    ("part", "before", "after"),
    [
        ("opening paragraph", "tips.", "shortcuts."),
        ("post body", "Read the", "Open the"),
    ],
    ids=["opening-paragraph", "post-body"],
)
def test_check_reports_stale_news_until_regenerated(
    dated_news_site, monkeypatch, capsys, part, before, after
):
    source = dated_news_site / "news/2026-04-04-alpha-update.md"
    text = source.read_text()
    assert before in text
    source.write_text(text.replace(before, after))
    unchanged = {path: path.read_bytes() for path in dated_news_site.glob("*.html")}
    assert _run_site_command(dated_news_site, monkeypatch, "--check") != 0
    output = capsys.readouterr().out
    assert "news-2026-04-04-alpha-update.html: out of date" in output
    assert ("news.html: out of date" in output) == (part == "opening paragraph")
    assert "--news" in output
    assert {path: path.read_bytes() for path in dated_news_site.glob("*.html")} == unchanged
    assert _run_site_command(dated_news_site, monkeypatch, "--news") == 0
    assert _run_site_command(dated_news_site, monkeypatch, "--check") == 0
    assert after in (dated_news_site / "news-2026-04-04-alpha-update.html").read_text()
    if part == "opening paragraph":
        assert after in (dated_news_site / "news.html").read_text()


def test_news_commands_reject_unpublished_image_reference(dated_news_site, monkeypatch, capsys):
    shutil.copyfile(dated_news_site / "img/dashboard.gif", dated_news_site / "news/dashboard.gif")
    source = dated_news_site / "news/2026-04-04-alpha-update.md"
    source.write_text(source.read_text().replace("img/dashboard.gif", "news/dashboard.gif"))
    for mode in ("--news", "--check"):
        capsys.readouterr()
        assert _run_site_command(dated_news_site, monkeypatch, mode) != 0, mode
        output = capsys.readouterr().out
        assert "news-2026-04-04-alpha-update.html: invalid link news/dashboard.gif" in output
    source.write_text(source.read_text().replace("news/dashboard.gif", "img/dashboard.gif"))
    for mode in ("--news", "--check"):
        assert _run_site_command(dated_news_site, monkeypatch, mode) == 0, mode


@pytest.mark.browser
def test_why_workdash_video_is_embedded_directly(tmp_path):
    browser = (
        os.environ.get("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
    )
    assert browser, "Chromium is required (set CHROME_BIN)"
    post = escape((SITE / "news-2026-12-09-why-workdash.html").read_text(), quote=True)
    preview = tmp_path / "preview.html"
    preview.write_text(
        f'<!doctype html><iframe width="390" height="800" srcdoc="{post}" '
        'onload="check(this.contentDocument)"></iframe>'
        """<script>
        function check(doc) {
            const video = doc.querySelector('.video-frame iframe');
            document.body.dataset.videoWorks = video &&
                video.src === 'https://www.youtube-nocookie.com/embed/rKMsjjO_gmg' &&
                !doc.querySelector('.video-frame button');
            if (video) video.remove();
        }
        </script>"""
    )
    view = subprocess.run(
        [
            browser,
            "--headless",
            "--no-sandbox",
            f"--user-data-dir={tmp_path / 'chrome'}",
            "--dump-dom",
            preview.as_uri(),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout
    assert 'data-video-works="true"' in view


@pytest.mark.browser
def test_news_post_image_fits_phone_width(dated_news_site, tmp_path):
    browser = (
        os.environ.get("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
    )
    assert browser, "Chromium is required (set CHROME_BIN)"
    post = escape((dated_news_site / "news-2026-04-04-alpha-update.html").read_text(), quote=True)
    preview = dated_news_site / "preview.html"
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
    view = subprocess.run(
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
    assert 'data-image-fits="true"' in view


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


@pytest.mark.parametrize(
    "corrupt",
    [None, b"regular", b"bold"],
    ids=["valid", "regular-checksum", "bold-checksum"],
)
def test_setup_downloads_and_verifies_pinned_assets(tmp_path, monkeypatch, corrupt):
    monkeypatch.syspath_prepend(str(SITE))
    generate = importlib.import_module("generate")
    assets = (
        (
            "agg-1.5.0",
            "https://github.com/asciinema/agg/releases/download/v1.5.0/"
            "agg-x86_64-unknown-linux-gnu",
            b"agg",
            "59673469d625df6f55c72159c84ffbb7af1348ac379d0e79db43f4b80fb986a3",
        ),
        (
            "fonts/NotoEmoji.ttf",
            "https://raw.githubusercontent.com/google/fonts/"
            "b979dba422e445492b0eb9951ac52ee0b4d648c3/ofl/notoemoji/NotoEmoji%5Bwght%5D.ttf",
            b"noto",
            "de6c18832938afc99caf132b39d6a30a19bac7f2e812e28db2535b4608d27551",
        ),
        (
            "fonts/JetBrainsMono-Regular.ttf",
            "https://raw.githubusercontent.com/JetBrains/JetBrainsMono/v2.304/fonts/ttf/"
            "JetBrainsMono-Regular.ttf",
            b"regular",
            "a0bf60ef0f83c5ed4d7a75d45838548b1f6873372dfac88f71804491898d138f",
        ),
        (
            "fonts/JetBrainsMono-Bold.ttf",
            "https://raw.githubusercontent.com/JetBrains/JetBrainsMono/v2.304/fonts/ttf/"
            "JetBrainsMono-Bold.ttf",
            b"bold",
            "5590990c82e097397517f275f430af4546e1c45cff408bde4255dad142479dcb",
        ),
    )
    contents = {url: data for _, url, data, _ in assets}
    digests = {data: digest for _, _, data, digest in assets}
    open_request = MagicMock(side_effect=lambda url: BytesIO(contents[url]))

    def hash_sample(data):
        digest = MagicMock()
        digest.hexdigest.return_value = "0" * 64 if data == corrupt else digests[data]
        return digest

    sha256 = MagicMock(side_effect=hash_sample)
    monkeypatch.setattr(generate.urllib.request, "urlopen", open_request)
    monkeypatch.setattr(generate.hashlib, "sha256", sha256)
    monkeypatch.setattr(sys, "argv", ["generate.py", "--setup", "--work", str(tmp_path)])

    if corrupt:
        name = next(Path(path).name for path, _, data, _ in assets if data == corrupt)
        with pytest.raises(RuntimeError, match=f"{name} checksum mismatch"):
            generate.main()
        assert not (tmp_path / "fonts" / name).exists()
        return

    assert generate.main() == 0
    assert [call.args[0] for call in open_request.call_args_list] == [
        url for _, url, _, _ in assets
    ]
    assert [call.args[0] for call in sha256.call_args_list] == [data for _, _, data, _ in assets]
    for path, _, data, _ in assets:
        assert (tmp_path / path).read_bytes() == data
    assert (tmp_path / "agg-1.5.0").stat().st_mode & 0o111


@pytest.mark.parametrize(
    "missing",
    [
        "agg-1.5.0",
        "fonts/NotoEmoji.ttf",
        "fonts/JetBrainsMono-Regular.ttf",
        "fonts/JetBrainsMono-Bold.ttf",
    ],
)
def test_capture_requires_renderer_and_every_font(tmp_path, monkeypatch, capsys, missing):
    monkeypatch.syspath_prepend(str(SITE))
    generate = importlib.import_module("generate")
    required = (
        "agg-1.5.0",
        "fonts/NotoEmoji.ttf",
        "fonts/JetBrainsMono-Regular.ttf",
        "fonts/JetBrainsMono-Bold.ttf",
    )
    for name in required:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if name != missing:
            path.touch()
    monkeypatch.setattr(sys, "argv", ["generate.py", "dashboard", "--work", str(tmp_path)])
    monkeypatch.setattr(generate, "config_snapshot", MagicMock(return_value={}))
    build = MagicMock()
    monkeypatch.setattr(generate, "build", build)
    monkeypatch.setattr(generate, "capture", MagicMock())
    monkeypatch.setattr(generate, "render", MagicMock())
    monkeypatch.setattr(generate, "validate_capture", MagicMock())
    monkeypatch.setattr(generate, "report", MagicMock(return_value=0))

    with pytest.raises(SystemExit) as exit_info:
        generate.main()

    assert exit_info.value.code == 2
    assert "run --setup first" in capsys.readouterr().err
    build.assert_not_called()


def test_render_selects_jetbrains_mono(tmp_path, monkeypatch):
    from capture import render

    run = MagicMock()
    monkeypatch.setattr(render.subprocess, "run", run)
    image = MagicMock()
    image.__enter__.return_value = image
    image.n_frames = 1
    monkeypatch.setattr("PIL.Image.open", MagicMock(return_value=image))
    renderer = tmp_path / "agg-1.5.0"
    cast = tmp_path / "dashboard.cast"
    output = tmp_path / "output.gif"

    render.render_cast(renderer, cast, output)

    run.assert_called_once_with(
        [
            str(renderer),
            "--font-dir",
            str(tmp_path / "fonts"),
            "--font-family",
            "JetBrains Mono",
            "--font-size",
            "16",
            "--theme",
            "asciinema",
            "--idle-time-limit",
            "1",
            str(cast),
            str(tmp_path / "dashboard.gif"),
        ],
        check=True,
    )
    image.convert.return_value.save.assert_called_once_with(output)


def test_full_site_build_refreshes_news_and_demo_digests(site_copy, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SITE))
    generate = importlib.import_module("generate")
    monkeypatch.setattr(generate, "__file__", str(site_copy / "generate.py"))
    (tmp_path / "agg-1.5.0").touch()
    (tmp_path / "fonts").mkdir()
    (tmp_path / "fonts/NotoEmoji.ttf").touch()
    (tmp_path / "fonts/JetBrainsMono-Regular.ttf").touch()
    (tmp_path / "fonts/JetBrainsMono-Bold.ttf").touch()
    monkeypatch.setattr(sys, "argv", ["generate.py", "--work", str(tmp_path)])
    monkeypatch.setattr(generate, "build", MagicMock(return_value={}))
    capture = MagicMock()
    monkeypatch.setattr(generate, "capture", capture)
    monkeypatch.setattr(generate, "validate_capture", MagicMock())

    def render(python, renderer, cast, output, animated, card):
        if output.name == "viewer.gif":
            output.write_bytes(output.read_bytes() + b"new render")

    monkeypatch.setattr(generate, "render", render)

    (site_copy / "news/2026-04-04-example.md").write_text("A **complete** update.\n")
    assert generate.main() == 0
    capture.assert_called()
    assert (
        'href="news-2026-04-04-example.html">Example</a>' in (site_copy / "news.html").read_text()
    )
    assert (
        "A <strong>complete</strong> update."
        in (site_copy / "news-2026-04-04-example.html").read_text()
    )
    assert _run_site_command(site_copy, monkeypatch, "--check") == 0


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
    (tmp_path / "fonts/JetBrainsMono-Regular.ttf").touch()
    (tmp_path / "fonts/JetBrainsMono-Bold.ttf").touch()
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
    (tmp_path / "fonts/JetBrainsMono-Regular.ttf").touch()
    (tmp_path / "fonts/JetBrainsMono-Bold.ttf").touch()
    monkeypatch.setattr(sys, "argv", ["generate.py", "dashboard", "--work", str(tmp_path)])
    monkeypatch.setattr(generate, "config_snapshot", MagicMock(return_value={}))

    def build(root, work):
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
        ("analyze-dialog", "(a) Perform issue analysis", "(v) View current analysis"),
        ("viewer", "Make it easier to pick up work together. Comments (0)", "Acceptance criteria"),
        (
            "analyze-dialog",
            "(a) Perform issue analysis \ue0b0",
            "unsupported terminal glyphs",
        ),
    ],
)
def test_capture_rejects_missing_claimed_content(tmp_path, monkeypatch, shot, text, missing):
    source = SITE
    monkeypatch.syspath_prepend(str(source))
    generate = importlib.import_module("generate")
    (tmp_path / "agg-1.5.0").touch()
    (tmp_path / "fonts").mkdir()
    (tmp_path / "fonts/NotoEmoji.ttf").touch()
    (tmp_path / "fonts/JetBrainsMono-Regular.ttf").touch()
    (tmp_path / "fonts/JetBrainsMono-Bold.ttf").touch()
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
    homepage = site / "index.html"
    homepage.write_text(
        homepage.read_text().replace("news-2026-12-09-why-workdash.html", "news.html")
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
