# Contributing to workdash

## Core rules

- **BDD first.** Every new feature must start with a scenario under
  [`features/`](features/). Every change to existing behavior must update
  the relevant `.feature` file **before** any implementation or test code
  is modified.
- **BDD is for user-facing behavior only.** Scenarios describe behavior that a user, API client, or external observer can verify. Implementation details, corner cases, and internal mechanisms belong in normal unit/integration tests, not in BDD feature files.
- **Tests must pass.** Run `PYTHONPATH=src pytest` from the repository root.
- **Match the existing style.** Run `ruff check src tests` and
  `ruff format src tests` before submitting.
- **Keep changes focused.** One logical change per pull request.
- **No unrelated cleanup.** Don't mix refactors with feature or bug fix PRs.

To run the video rendering tests, install ffmpeg and ffprobe on PATH and run
`python site/generate.py --setup` to install the pinned agg renderer. Install
`.[test]` for Pillow and the other test dependencies. Production video tests also
require the pinned DejaVu Sans Mono font; see [video setup](video/README.md#production-export).

## Product behavior

Canonical product behavior is described in [`features/`](features/). The
`.feature` files are the source of truth for what the software does: they are
product specifications first and executable BDD scenarios second. BDD is the
integration point between humans and agents collaborating on the project.

## Releases

Releases are cut by pushing a version tag in `N.N.N` format. The tag must match
the `version` field in `pyproject.toml`.

The release workflow validates the tag, runs lint and tests, builds the wheel
and source distribution, attaches both artifacts to a generated GitHub Release,
and publishes the distribution to PyPI through PyPI Trusted Publishing.

PyPI must be configured with a trusted publisher for this repository and the
`.github/workflows/release.yml` workflow before the first publish can succeed.

## Website news

Add a Markdown file under `site/news/` named `YYYY-MM-DD-title-words.md`, for
example `2026-04-30-workdash-0.7.0.md`. The filename becomes the post URL and
supplies the date and title, so keep it stable once published. Start with a
short introductory paragraph for the excerpt and use `##` for sections (the
page already displays the title). Write local links relative to the published
`site/` root, for example `work.html` or `img/dashboard.gif`.

News posts must not require dynamic content generation. Create screenshots and
other assets before publishing and check them in as static files. Site builds
and deploys must use those files as-is.

From the repository root, build and check the news without screenshot tools.
Use `site/requirements.txt` to match the Markdown version used by PR checks
and GitHub Pages:

```bash
uv run --no-project --with-requirements site/requirements.txt python site/generate.py --news
uv run --no-project --with-requirements site/requirements.txt python -B site/generate.py --check
```

To regenerate screenshots and news together, first set up the screenshot renderer
with `python3 site/generate.py --setup`, then run the build command without
`--news` or a shot name.
`--check` renders news in memory to detect stale HTML and never writes pages.
It also checks that local references point to files Pages will ship (top-level
HTML and CSS, and files under `img/`).

Include the Markdown source, regenerated `site/news.html`, and any changed
`site/news-*.html` in your change. Publication stages the flat HTML files, not
the Markdown sources. If removing a post, rebuild to remove its generated page.

## Zellij updates

The **Update Zellij** workflow checks upstream release pages daily and can be
run manually on the default branch. It proposes each stable release newer than
that branch's pin, even if several arrive between checks. Each version gets at
most one pin-only PR; regular PR checks install and test that pin. The workflow
does not merge PRs. For this rollout, `0.46.1` is the first eligible proposal;
versions through `0.46.0` are not backfilled. This cutoff does not affect what
Workdash installs.

Install a GitHub App on this repository only, with repository permissions
**Contents: Read and write** and **Pull requests: Read and write**. Set the
Actions variable `ZELLIJ_UPDATER_APP_CLIENT_ID` to its client ID and the Actions
secret `ZELLIJ_UPDATER_APP_PRIVATE_KEY` to its PEM private key. The workflow
uses a repository-scoped installation token to push the branch and open the PR
so ordinary `pull_request` CI runs without the default token's approval gate.

After merging the workflow, run **Update Zellij** on `main` from the Actions
page. If `v0.46.1` is still the newest eligible release, check for one PR
changing only the pin to `0.46.1`, and confirm both Testing jobs report that
version and pass with real Zellij. Run the updater again to verify it does not
open a second PR. If a push succeeded but PR creation failed, rerun the
workflow: it reuses a branch only if it verifies the expected pin-only commit
against the branch's original base. Unexpected branches are reported and left
untouched; failures for one release do not block later proposals.

## Reporting bugs

Open an issue at <https://github.com/amol-/workdash/issues> with:

- what you ran,
- what you expected,
- what happened instead.

## License

By contributing, you agree that your contributions will be licensed under
the project's GPLv3 license.

## Real Joplin sync tests

Install Node.js and the pinned Joplin terminal client in a temporary directory,
then run the real-client integration and BDD scenarios (ordinary tests skip them):

```bash
mkdir -p /tmp/workdash-joplin
npm install --prefix /tmp/workdash-joplin joplin@3.7.1
export JOPLIN_CLI=/tmp/workdash-joplin/node_modules/.bin/joplin
PYTHONPATH=src uv run pytest -n 0 tests/test_joplin_e2e.py
PYTHONPATH=src uv run pytest -n 0 tests/bdd/test_features.py::test_read_analysis_and_share_notes_with_a_coding_agent
```

The tests use temporary Joplin profiles and a local WebDAV server; they do not
modify your Joplin profile.
