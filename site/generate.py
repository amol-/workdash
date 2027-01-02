#!/usr/bin/env python3
"""Regenerate the website's images and news, or check the published pages."""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.request
from datetime import date
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from string import Template
from textwrap import shorten
from urllib.parse import unquote, urlsplit

from capture.drive import capture
from capture.render import render
from capture.shots import SHOTS
from capture.world import build
from capture.zellij_teardown import ZellijTeardownError

PAGES = ("index", "work", "review", "agentic", "control", "knowledge", "news")
DEMO_DIGESTS = "capture/demo-digests.json"
DEMO_REFERENCES = {
    "viewer": ("work.html", (("view", "img", "src"), ("view", "figure", "data-full"))),
    "analysis-viewer": ("work.html", (("analyze", "img", "src"), ("analyze", "a", "href"))),
    "loop": ("agentic.html", (("demo", "picture/source", "srcset"), ("demo", "a", "href"))),
    "dashboard-progress": ("agentic.html", (("demo", "picture/img", "src"),)),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shot", nargs="?", choices=SHOTS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="check the pages without writing them")
    mode.add_argument(
        "--news", action="store_true", help="build and check news without screenshots"
    )
    parser.add_argument("--setup", action="store_true", help="download the renderer and its fonts")
    parser.add_argument("--list", action="store_true", help="list available captures")
    parser.add_argument(
        "--work",
        type=Path,
        default=Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        / "workdash-site-capture",
    )
    parser.add_argument("--keep-work", action="store_true")
    args = parser.parse_args()
    site = Path(__file__).resolve().parent
    if args.check:
        return report(site, verify_news=True)
    renderer = args.work / "agg-1.5.0"
    font = args.work / "fonts/NotoEmoji.ttf"
    regular = args.work / "fonts/JetBrainsMono-Regular.ttf"
    bold = args.work / "fonts/JetBrainsMono-Bold.ttf"
    if args.setup:
        for path, url, sha256 in (
            (
                renderer,
                "https://github.com/asciinema/agg/releases/download/v1.5.0/agg-x86_64-unknown-linux-gnu",
                "59673469d625df6f55c72159c84ffbb7af1348ac379d0e79db43f4b80fb986a3",
            ),
            (
                font,
                "https://raw.githubusercontent.com/google/fonts/"
                "b979dba422e445492b0eb9951ac52ee0b4d648c3/ofl/notoemoji/NotoEmoji%5Bwght%5D.ttf",
                "de6c18832938afc99caf132b39d6a30a19bac7f2e812e28db2535b4608d27551",
            ),
            (
                regular,
                "https://raw.githubusercontent.com/JetBrains/JetBrainsMono/v2.304/fonts/ttf/"
                "JetBrainsMono-Regular.ttf",
                "a0bf60ef0f83c5ed4d7a75d45838548b1f6873372dfac88f71804491898d138f",
            ),
            (
                bold,
                "https://raw.githubusercontent.com/JetBrains/JetBrainsMono/v2.304/fonts/ttf/"
                "JetBrainsMono-Bold.ttf",
                "5590990c82e097397517f275f430af4546e1c45cff408bde4255dad142479dcb",
            ),
        ):
            with urllib.request.urlopen(url) as download:
                data = download.read()
            if hashlib.sha256(data).hexdigest() != sha256:
                raise RuntimeError(f"{path.name} checksum mismatch")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            print(f"Installed {path}")
        renderer.chmod(0o755)
        return 0
    if args.list:
        for name, (page, size, _, _) in SHOTS.items():
            print(f"{name:20} {page:15} {size[0]}x{size[1]}")
        return 0
    if not args.news and not all(path.is_file() for path in (renderer, font, regular, bold)):
        parser.error("run --setup first to install the renderer and its fonts")
    if args.news or args.shot is None:
        try:
            _build_news(site)
        except (ValueError, ModuleNotFoundError) as error:
            parser.error(str(error))
    if args.news:
        return report(site)
    work = Path(tempfile.mkdtemp(dir=args.work))
    real_config = config_snapshot()
    demo_digests = {}
    try:
        names = ["dashboard" if args.shot == "og-card" else args.shot] if args.shot else SHOTS
        for name in names:
            if name == "og-card":
                continue
            page, size, steps, animated = SHOTS[name]
            # Every shot gets its own world, so one capture never depends on another.
            env = build(site.parent, work / name)
            cast = work / f"{name}.cast"
            capture(env, size, steps, cast)
            gh_errors = work / name / "home/gh-errors.log"
            if gh_errors.exists():
                raise RuntimeError(f"Unsupported gh calls:\n{gh_errors.read_text()}")
            validate_capture(name, cast)
            output = site / "img" / f"{name}.gif"
            card = site / "img/og-card.png" if name == "dashboard" else None
            render(work / name / "venv/bin/python", renderer, cast, output, animated, card)
            if name in DEMO_REFERENCES:
                demo_digests[name] = hashlib.sha256(output.read_bytes()).hexdigest()
            print(f"{name}: {output}")
            if card:
                print(f"og-card: {card}")
    finally:
        if isinstance(sys.exception(), ZellijTeardownError):
            print(f"Scratch kept: {work}", file=sys.stderr)
        elif args.keep_work:
            print(f"Scratch: {work}")
        else:
            shutil.rmtree(work)
        if sys.exception() is None and config_snapshot() != real_config:
            raise RuntimeError("Real workdash configuration changed during capture")
    if demo_digests:
        manifest = site / DEMO_DIGESTS
        approved = json.loads(manifest.read_text()) if manifest.is_file() else {}
        approved.update(demo_digests)
        manifest.write_text(json.dumps(approved, indent=2, sort_keys=True) + "\n")
    return report(site)


def validate_capture(name, cast):
    """Refuse images whose terminal output does not demonstrate the site's claims."""
    raw = "".join(
        event[2]
        for line in cast.read_text().splitlines()[1:]
        if (event := json.loads(line))[1] == "o"
    )
    text = re.sub(
        r"\x1b(?:\][^\x1b\x07]*(?:\x07|\x1b\\)|P[^\x1b]*\x1b\\|\[[0-?]*[ -/]*[@-~]|[()][A-Z0-9]|[=>])",
        "",
        raw,
    )
    markers = {
        "dashboard": (
            "PR 51",
            "RV 52",
            "TD 7",
            "IS 44",
            "IS 42",
            "Coordinate workspace rollout",
            "✓✓PR 51",
        ),
        "dashboard-progress": (
            "demo/project#42",
            "developing (implement)",
            "Claude Code",
            "Checking the README link and the example",
        ),
        "analyze-dialog": (
            "(v) View current analysis",
            "(a) Perform issue analysis",
            "(Esc) Cancel",
        ),
        "analysis-viewer": (
            "Contributor handoff",
            "demo/project#42",
            "Findings",
            "no shared place to record what changed",
            "Proposed approach",
            "Verification",
            "in a fresh checkout",
        ),
        "viewer": (
            "Acceptance criteria",
            "Context",
            "has to ask what changed",
            "Expected behavior",
            "Add a filled-in example that a new contributor can follow.",
        ),
        "agent-session": (
            "code_demo_project_42",
            "Claude Code",
            "Staged transcript",
            "Write(HANDOFF.md)",
            "Ready to work together.",
        ),
        "branchdiff": ("README.md (+2, -0)", "Coordinate work and share progress."),
        "code-menu": ("Code menu:", "(1) claude", "(2) codex", "(d) branchdiff", "(r) auto review"),
        "loop": (
            "[automerge]",
            "developing (implement)",
            "Claude Code",
            "Staged transcript",
            "Write(HANDOFF.md)",
            "Checking the README link and the example",
            "reviewing",
            "(closed)",
        ),
    }
    if any("\ue000" <= char <= "\uf8ff" or char == "\ufffd" for char in text):
        raise RuntimeError(f"{name}: capture contains unsupported terminal glyphs")
    missing = [marker for marker in markers[name] if marker not in text]
    if name == "dashboard" and "\x1b[38;5;80m\x1b[1mCoordinate workspace rollout" not in raw:
        missing.append("native sub-issue title highlight")
    if missing:
        raise RuntimeError(f"{name}: capture missing expected content: {', '.join(missing)}")


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.links = []
        self.metadata = {}
        self.anchors = set()
        self.navigation = set()
        self.in_nav = False
        self.section = None
        self.in_picture = False
        self.demo_elements = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "section":
            self.section = attrs.get("id")
        if tag == "picture":
            self.in_picture = True
        if self.section and tag in {"a", "figure", "img", "source"}:
            element = f"picture/{tag}" if self.in_picture else tag
            self.demo_elements.setdefault((self.section, element), []).append(attrs)
        if "id" in attrs:
            self.ids.add(attrs["id"])
        if tag == "nav":
            self.in_nav = True
        if tag == "a" and (href := attrs.get("href")):
            self.anchors.add(href)
            if self.in_nav:
                self.navigation.add(href)
        for name in ("href", "src", "data-full"):
            if attrs.get(name):
                self.links.append(attrs[name])
        if tag == "meta" and "content" in attrs:
            self.metadata[attrs.get("property", attrs.get("name"))] = attrs["content"]

    def handle_endtag(self, tag):
        if tag == "nav":
            self.in_nav = False
        if tag == "section":
            self.section = None
        if tag == "picture":
            self.in_picture = False


def check_pages(site, *, verify_news=False):
    """Return the problems of the published pages and how many pages were read."""
    news_pages = _news_pages(site)
    paths = [site / f"{name}.html" for name in PAGES] + sorted(news_pages)
    errors = [
        f"{path.name}: no matching news source; rebuild with --news"
        for path in sorted(set(site.glob("news-*.html")) - news_pages.keys())
    ]
    expected_news = {}
    if verify_news:
        try:
            expected_news = _render_news(site, news_pages)
        except (ValueError, ModuleNotFoundError) as error:
            errors.append(str(error))

    # Match the Pages staging step: top-level HTML/CSS and the img tree.
    published = {
        path
        for pattern in ("*.html", "*.css", "img/**/*")
        for path in site.glob(pattern)
        if path.is_file() and not path.relative_to(site).parts[0].startswith(".")
    }
    pages = {}
    for path in paths:
        if not path.is_file():
            errors.append(f"{path.name}: missing page")
            continue
        html = path.read_text(encoding="utf-8")
        if path in expected_news and html != expected_news[path]:
            errors.append(f"{path.name}: out of date; rebuild with --news")
        page = Page()
        page.feed(html)
        pages[path] = page
    if (news_index := pages.get(site / "news.html")) is not None:
        for path in sorted(news_pages):
            if path.name not in news_index.anchors:
                errors.append(f"news.html: missing post link {path.name}; rebuild with --news")
    for path, page in pages.items():
        for link in {
            "work.html",
            "review.html",
            "agentic.html",
            "control.html",
            "knowledge.html",
            "news.html",
            "index.html#install",
        } - page.navigation:
            errors.append(f"{path.name}: missing navigation link {link}")
        for key in (
            "og:title",
            "og:description",
            "og:image",
            "og:image:width",
            "og:image:height",
            "og:image:alt",
            "og:url",
            "og:type",
            "twitter:card",
            "twitter:title",
            "twitter:description",
            "twitter:image",
        ):
            if not page.metadata.get(key):
                errors.append(f"{path.name}: missing {key}")
        image = page.metadata.get("og:image")
        if image:
            image_path = unquote(urlsplit(image).path)
            if image_path.startswith("/workdash/"):
                image_path = image_path.removeprefix("/workdash/")
            if Path(os.path.normpath(site / image_path)) not in published:
                errors.append(f"{path.name}: missing social image {image}")
        for link in page.links:
            url = urlsplit(link)
            if url.scheme or url.netloc:
                continue
            target = Path(os.path.normpath(path.parent / unquote(url.path))) if url.path else path
            if target not in published or (
                url.fragment
                and (target not in pages or unquote(url.fragment) not in pages[target].ids)
            ):
                errors.append(f"{path.name}: invalid link {link}")
    errors.extend(_check_demos(site, pages))
    return errors, len(pages)


def report(site, *, verify_news=False):
    errors, count = check_pages(site, verify_news=verify_news)
    if errors:
        print("\n".join(errors))
        return 1
    print(f"Checked {count} pages: links, images and social metadata OK")
    return 0


def config_snapshot():
    """Hash the real configuration, ignoring the log the user's own dashboard appends."""
    config = Path.home() / ".config/workdash"
    if not config.exists():
        return None
    return {
        str(path.relative_to(config)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in config.rglob("*")
        if path.is_file() and path.name != "workdash.log"
    }


def _check_demos(site, pages):
    """Check where each demo is served and whether it is the validated render."""
    manifest = site / DEMO_DIGESTS
    try:
        approved = json.loads(manifest.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return [f"{DEMO_DIGESTS}: missing or invalid; regenerate the demo captures"]

    errors = []
    for name, (page_name, references) in DEMO_REFERENCES.items():
        asset = f"img/{name}.gif"
        if (page := pages.get(site / page_name)) is not None:
            for section, element, attribute in references:
                expected = {attribute: asset}
                if element == "picture/source":
                    expected["media"] = "(prefers-reduced-motion: no-preference)"
                if not any(
                    expected.items() <= attrs.items()
                    for attrs in page.demo_elements.get((section, element), ())
                ):
                    attributes = " ".join(f'{key}="{value}"' for key, value in expected.items())
                    errors.append(f"{page_name}#{section}: expected {element} with {attributes}")
        image = site / asset
        if not image.is_file():
            errors.append(f"{asset}: missing demo capture")
        elif hashlib.sha256(image.read_bytes()).hexdigest() != approved.get(name):
            errors.append(f"{asset}: capture digest mismatch; restore it or regenerate {name}")
    return errors


def _build_news(site):
    rendered = _render_news(site, _news_pages(site))
    for path, html in rendered.items():
        path.write_text(html, encoding="utf-8")
    for path in set(site.glob("news-*.html")) - rendered.keys():
        path.unlink()


def _render_news(site, news_pages):
    if news_pages:
        try:
            from markdown import Markdown
        except ModuleNotFoundError as error:
            raise ModuleNotFoundError(
                "install the site renderer with `uv run --no-project "
                "--with-requirements site/requirements.txt`"
            ) from error
        markdown = Markdown(extensions=["fenced_code", "toc"])

    template = Template((site / "news/page.tmpl").read_text(encoding="utf-8"))
    rendered = {}
    entries = []
    for path, source in sorted(news_pages.items(), reverse=True):
        match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})-([a-z0-9]+(?:[.-][a-z0-9]+)*)", source.stem)
        try:
            if not match:
                raise ValueError
            published = date.fromisoformat(match[1]).isoformat()
        except ValueError as error:
            raise ValueError(
                f"{source.name}: expected a valid YYYY-MM-DD-title.md filename"
            ) from error
        title = match[2].replace("-", " ").capitalize()
        body = markdown.reset().convert(source.read_text(encoding="utf-8"))
        paragraph = _FirstParagraph()
        paragraph.feed(body)
        excerpt = shorten("".join(paragraph.text), width=240, placeholder="…")
        if not excerpt:
            raise ValueError(f"{source.name}: start the post with a text paragraph")

        timestamp = f'<time datetime="{published}">{published}</time>'
        entries.append(
            f"        <article>\n"
            f'          <h2><a href="{path.name}">{title}</a></h2>\n'
            f"          {timestamp}\n"
            f"          <p>{escape(excerpt)}</p>\n"
            f"        </article>"
        )
        rendered[path] = template.substitute(
            title=f"{title} — workdash news",
            description=escape(excerpt),
            filename=path.name,
            current="",
            content=(
                f'        <p><a href="news.html">&larr; Back to News</a></p>\n'
                '        <article class="news-post">\n'
                f"          <h1>{title}</h1>\n"
                f"          {timestamp}\n"
                f"{body}\n"
                f"        </article>"
            ),
        )

    index = site / "news.html"
    rendered[index] = template.substitute(
        title="News — workdash",
        description="Release notes and updates from Workdash.",
        filename=index.name,
        current=' aria-current="page"',
        content="        <h1>News</h1>\n"
        + ("\n".join(entries) if entries else "        <p>No news has been published yet.</p>"),
    )
    return rendered


def _news_pages(site):
    # Flat HTML output is picked up by the same staging rule as the other pages.
    return {site / f"news-{source.stem}.html": source for source in (site / "news").glob("*.md")}


class _FirstParagraph(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self._reading = False
        self._done = False

    def handle_starttag(self, tag, attrs):
        if tag == "p" and not self._done:
            self._reading = True
        if tag == "br" and self._reading:
            self.text.append(" ")

    def handle_endtag(self, tag):
        if tag == "p":
            self._reading = False
            self._done = True

    def handle_data(self, data):
        if self._reading:
            self.text.append(data)


if __name__ == "__main__":
    raise SystemExit(main())
