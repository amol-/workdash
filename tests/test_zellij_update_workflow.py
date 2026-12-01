"""Exercise the updater's shell steps with a local remote and offline GitHub CLI."""

import json
import re
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

_WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/update-zellij.yml"
_PIN = "src/workdash/config.py"
_SOURCE = '# The updater must not change this line.\nZELLIJ_VERSION = "1.9.2"\n'


def test_github_only_mints_and_uses_app_token_for_new_releases():
    workflow = _WORKFLOW.read_text()
    [app] = re.findall(
        r"^      - uses: actions/create-github-app-token@[^\n]+\n((?:^ {8}[^\n]+\n)+)",
        workflow,
        re.MULTILINE,
    )
    [proposal] = re.findall(
        r"^      - name: Open a pin-only pull request\n((?:^ {8}[^\n]+\n)+)", workflow, re.MULTILINE
    )
    guard = "        if: steps.release.outputs.version != ''"
    assert guard in app.splitlines()
    assert guard in proposal.splitlines()
    assert "        id: app" in app.splitlines()
    assert "          permission-contents: write" in app.splitlines()
    assert "          permission-pull-requests: write" in app.splitlines()
    assert "          GH_TOKEN: ${{ steps.app.outputs.token }}" in proposal.splitlines()
    assert "          VERSION: ${{ steps.release.outputs.version }}" in proposal.splitlines()
    assert "          persist-credentials: false" in workflow.splitlines()


@pytest.fixture
def updater(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    (bin_dir / "curl").write_text('#!/bin/sh\ncat "$RUNNER_TEMP/release.json"\n')
    (bin_dir / "gh").write_text(
        dedent("""\
            #!/bin/bash
            set -eu
            case "$*" in
              "api --method GET repos/test/workdash/pulls -f state=all -f head=test:"*" --jq length")
                branch=${8#head=test:}
                grep -cFx "$branch" "$RUNNER_TEMP/pulls" || true ;;
              "auth setup-git") ;;
              "pr create --repo test/workdash --base main --head "*)
                branch=$8
                [[ "${10}" == "Update Zellij to ${branch#deps/zellij-v}" ]]
                git ls-remote --exit-code origin "refs/heads/$branch" >/dev/null
                echo "$branch" >> "$RUNNER_TEMP/pulls" ;;
              *) echo "Unexpected gh call: $*" >&2; exit 1 ;;
            esac
            """)
    )
    for name in ("curl", "gh"):
        (bin_dir / name).chmod(0o755)
    (tmp_path / "pulls").touch()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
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
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "Base")
    git("remote", "add", "origin", str(tmp_path / "remote"))
    git("push", "-q", "origin", "main")
    workflow = _WORKFLOW.read_text()

    def run(tag):
        (tmp_path / "release.json").write_text(
            json.dumps({"draft": False, "prerelease": False, "tag_name": tag})
        )
        output = tmp_path / "output"
        output.write_text("")
        git("reset", "--hard", "origin/main")

        def step(name, **step_env):
            [body] = re.findall(
                rf"^      - name: {name}\n(?:^        [^\n]*\n)*?^        run: \|\n"
                r"((?:^          .*\n|^\n)+)",
                workflow,
                flags=re.MULTILINE,
            )
            return subprocess.run(
                ["bash", "-euo", "pipefail", "-c", dedent(body)],
                cwd=checkout,
                env={**env, **step_env},
                text=True,
                capture_output=True,
                timeout=15,
            )

        release = step("Check latest stable release")
        if release.returncode or not output.read_text():
            return release
        return step(
            "Open a pin-only pull request", VERSION=output.read_text().strip().split("=")[1]
        )

    return run, git


@pytest.mark.parametrize("version", ["1.10.0", "2.0.1"])
def test_new_release_opens_one_pin_only_pr(updater, tmp_path, version):
    run, git = updater
    tag = f"v{version}"
    branch = f"deps/zellij-{tag}"
    ref = f"refs/heads/{branch}"
    assert (result := run(tag)).returncode == 0, result.stderr
    assert git("diff", "--name-only", "origin/main", f"origin/{branch}") == _PIN
    assert git("show", f"origin/{branch}:{_PIN}") == _SOURCE.replace("1.9.2", version).strip()
    original_branch = git("ls-remote", "origin", ref)
    assert (result := run(tag)).returncode == 0, result.stderr
    pulls = tmp_path / "pulls"
    assert pulls.read_text().splitlines() == [branch]
    assert git("ls-remote", "origin", ref) == original_branch

    # Simulate a push that succeeded before a PR could be created.
    pulls.write_text("")
    result = run(tag)
    assert result.returncode != 0
    assert "Inspect the branch" in result.stderr
    assert not pulls.read_text()
    assert git("ls-remote", "origin", ref) == original_branch


@pytest.mark.parametrize("tag", ["v1.9.2", "v1.8.99"])
def test_equal_or_older_release_does_not_write(updater, tmp_path, tag):
    run, git = updater
    assert (result := run(tag)).returncode == 0, result.stderr
    assert git("ls-remote", "--heads", "origin").split()[1:] == ["refs/heads/main"]
    assert not (tmp_path / "pulls").read_text()
