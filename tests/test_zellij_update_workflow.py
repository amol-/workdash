"""Exercise the updater with a local remote and offline GitHub CLI."""

import json
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

_GITHUB = Path(__file__).resolve().parents[1] / ".github"
_UPDATER = _GITHUB / "scripts/update_zellij.py"
_PIN = "src/workdash/config.py"
_SOURCE = '# The updater must not change this line.\nZELLIJ_VERSION = "0.45.1"\n'


def test_github_only_mints_and_uses_app_token_for_new_releases():
    workflow = (_GITHUB / "workflows/update-zellij.yml").read_text()
    discovery, app, proposal = workflow.partition("      - uses: actions/create-github-app-token")
    app, proposal = proposal.split("      - name: Open pin-only pull requests")
    guard = "        if: steps.release.outputs.versions != ''"
    assert guard in app.splitlines()
    assert guard in proposal.splitlines()
    assert "          GH_TOKEN: ${{ github.token }}" in discovery.splitlines()
    assert "        id: app" in app.splitlines()
    assert "          permission-contents: write" in app.splitlines()
    assert "          permission-pull-requests: write" in app.splitlines()
    assert "          GH_TOKEN: ${{ steps.app.outputs.token }}" in proposal.splitlines()
    assert "          VERSIONS: ${{ steps.release.outputs.versions }}" in proposal.splitlines()
    assert "          persist-credentials: false" in discovery.splitlines()
    assert "          fetch-depth: 0" in discovery.splitlines()


@pytest.fixture
def updater(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        dedent("""\
            #!/bin/bash
            set -eu
            case "$*" in
              "api --paginate --slurp repos/zellij-org/zellij/releases?per_page=100")
                cat "$RUNNER_TEMP/releases.json" ;;
              "api --method GET repos/test/workdash/pulls -f state=all -f head=test:"*" --jq length")
                branch=${8#head=test:}
                grep -cFx "$branch" "$RUNNER_TEMP/pulls" || true ;;
              "auth setup-git") ;;
              "pr create --repo test/workdash --base main --head "*)
                branch=$8
                [[ "${10}" == "Update Zellij to ${branch#deps/zellij-v}" ]]
                git ls-remote --exit-code origin "refs/heads/$branch" >/dev/null
                if [[ "$branch" == "${FAIL_CREATE:-}" ]]; then
                  echo "Simulated PR creation failure" >&2
                  exit 1
                fi
                echo "$branch" >> "$RUNNER_TEMP/pulls" ;;
              *) echo "Unexpected gh call: $*" >&2; exit 1 ;;
            esac
            """)
    )
    gh.chmod(0o755)
    (tmp_path / "pulls").touch()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GITHUB_REPOSITORY": "test/workdash",
        "GITHUB_REPOSITORY_OWNER": "test",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "BASE": "main",
        "RUNNER_TEMP": str(tmp_path),
    }

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=checkout, env=env, text=True).strip()

    git("init", "-q", "--bare", "--initial-branch=main", str(tmp_path / "remote"))
    git("init", "-q", "--initial-branch=main")
    pin = checkout / _PIN
    pin.parent.mkdir(parents=True)
    pin.write_text(_SOURCE)
    git("add", _PIN)
    git("commit", "-qm", "Base")
    git("remote", "add", "origin", str(tmp_path / "remote"))
    git("push", "-q", "origin", "main")

    def run(*pages, fail_create=""):
        (tmp_path / "releases.json").write_text(json.dumps(pages))
        output = tmp_path / "output"
        output.write_text("")
        git("switch", "--detach", "origin/main")

        def step(mode, **step_env):
            return subprocess.run(
                [sys.executable, _UPDATER, mode],
                cwd=checkout,
                env={**env, **step_env},
                text=True,
                capture_output=True,
                timeout=15,
            )

        release = step("discover")
        assert release.returncode == 0, release.stderr
        versions = output.read_text().strip().removeprefix("versions=")
        return step("propose", VERSIONS=versions, FAIL_CREATE=fail_create) if versions else release

    return run, git, pin


def test_proposes_every_eligible_release_across_polls_and_pages(updater, tmp_path):
    run, git, _ = updater
    pulls = tmp_path / "pulls"
    historic = [_release("0.46.0"), _release("0.45.1"), _release("0.45.0")]
    first = [_release("0.46.1"), *historic]
    assert (result := run(first)).returncode == 0, result.stderr
    assert pulls.read_text().splitlines() == ["deps/zellij-v0.46.1"]
    first_tip = git("rev-parse", "origin/deps/zellij-v0.46.1")

    pages = (
        [_release("0.46.10"), _release("0.46.1"), _release("0.46.4", draft=True)],
        [
            _release("0.46.2"),
            _release("0.46.10"),
            _release("0.46.3-rc.1"),
            _release("0.46.3", prerelease=True),
            *historic,
        ],
    )
    for _ in range(2):
        assert (result := run(*pages)).returncode == 0, result.stderr
    branches = [f"deps/zellij-v{version}" for version in ("0.46.1", "0.46.2", "0.46.10")]
    assert pulls.read_text().splitlines() == branches
    assert git("rev-parse", f"origin/{branches[0]}") == first_tip
    for branch in branches:
        assert git("diff", "--name-only", "origin/main", f"origin/{branch}") == _PIN
        assert (
            git("show", f"origin/{branch}:{_PIN}")
            == _SOURCE.replace("0.45.1", branch.removeprefix("deps/zellij-v")).strip()
        )
    assert set(git("ls-remote", "--heads", "origin").split()[1::2]) == {
        f"refs/heads/{branch}" for branch in ["main", *branches]
    }


def test_no_proposals_at_or_below_current_pin(updater, tmp_path):
    run, git, pin = updater
    git("switch", "main")
    pin.write_text(_SOURCE.replace("0.45.1", "0.46.2"))
    git("commit", "-qam", "Advance pin")
    git("push", "origin", "main")
    assert (result := run([_release("0.46.1"), _release("0.46.2")])).returncode == 0, result.stderr
    assert git("ls-remote", "--heads", "origin").split()[1:] == ["refs/heads/main"]
    assert not (tmp_path / "pulls").read_text()


def test_retries_failed_create_after_main_advances_without_blocking_later_release(
    updater, tmp_path
):
    run, git, pin = updater
    interrupted, later = "deps/zellij-v0.46.1", "deps/zellij-v0.46.2"
    releases = [_release("0.46.1"), _release("0.46.2")]
    result = run(releases, fail_create=interrupted)
    assert result.returncode == 1
    assert "Simulated PR creation failure" in result.stderr
    tip = git("rev-parse", f"origin/{interrupted}")
    assert (tmp_path / "pulls").read_text().splitlines() == [later]

    git("switch", "main")
    pin.write_text(_SOURCE + "# A change on main since the interrupted push.\n")
    git("commit", "-qam", "Advance main")
    git("push", "origin", "main")
    assert (result := run(releases)).returncode == 0, result.stderr
    assert (tmp_path / "pulls").read_text().splitlines() == [later, interrupted]
    assert git("rev-parse", f"origin/{interrupted}") == tip


@pytest.mark.parametrize("unexpected", ["extra file", "extra line", "wrong version"])
def test_does_not_open_pr_for_or_overwrite_unexpected_branch(updater, tmp_path, unexpected):
    run, git, pin = updater
    branch = "deps/zellij-v0.46.1"
    git("switch", "-c", branch)
    version = "0.46.2" if unexpected == "wrong version" else "0.46.1"
    pin.write_text(_SOURCE.replace("0.45.1", version))
    if unexpected == "extra file":
        (tmp_path / "checkout/unrelated").touch()
        git("add", "unrelated")
    if unexpected == "extra line":
        pin.write_text(pin.read_text() + "# Unexpected content on proposal branch.\n")
    git("commit", "-qam", "Unexpected change")
    git("push", "origin", branch)
    tip = git("rev-parse", branch)
    result = run([_release("0.46.1")])
    assert result.returncode == 1
    assert f"Branch {branch} is not the expected pin-only commit" in result.stderr
    assert not (tmp_path / "pulls").read_text()
    assert git("ls-remote", "origin", f"refs/heads/{branch}").split()[0] == tip


def _release(version, **flags):
    return {"tag_name": f"v{version}", "draft": False, "prerelease": False, **flags}
