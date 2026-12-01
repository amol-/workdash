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
