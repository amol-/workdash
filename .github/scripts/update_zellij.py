"""Find stable Zellij releases and propose pin-only updates from the default branch."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

_PIN = Path("src/workdash/config.py")
_VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
_PIN_LINE = re.compile(rf'^ZELLIJ_VERSION = "({_VERSION})"$', re.MULTILINE)
# The rollout starts at v0.46.1; don't backfill older releases.
_FIRST_PROPOSAL = (0, 46, 1)


def main() -> int:
    if sys.argv[1:] == ["discover"]:
        current = _pin_version(_output("git", "show", f"HEAD:{_PIN}"))
        pages = json.loads(
            _output(
                "gh",
                "api",
                "--paginate",
                "--slurp",
                "repos/zellij-org/zellij/releases?per_page=100",
            )
        )
        eligible = set()
        for page in pages:
            for release in page:
                match = re.fullmatch(rf"v({_VERSION})", release["tag_name"])
                if match and not release["prerelease"] and not release["draft"]:
                    version = _version_number(match[1])
                    if version >= _FIRST_PROPOSAL and version > current:
                        eligible.add(version)
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            versions = " ".join(".".join(map(str, version)) for version in sorted(eligible))
            print(f"versions={versions}", file=output)
        return 0

    if sys.argv[1:] != ["propose"]:
        raise SystemExit("Usage: update_zellij.py discover|propose")

    repository = os.environ["GITHUB_REPOSITORY"]
    owner = os.environ["GITHUB_REPOSITORY_OWNER"]
    base_branch = os.environ["BASE"]
    base = _output("git", "rev-parse", "HEAD").strip()
    _output("gh", "auth", "setup-git")
    _output("git", "config", "user.name", "Workdash Zellij updater")
    _output("git", "config", "user.email", "workdash-zellij-updater@users.noreply.github.com")
    failed = False
    for version in os.environ["VERSIONS"].split():
        try:
            _propose(version, repository, owner, base_branch, base)
        except (ValueError, subprocess.CalledProcessError) as error:
            print(f"Zellij {version}: {error}", file=sys.stderr, flush=True)
            failed = True
    return int(failed)


def _propose(version: str, repository: str, owner: str, base_branch: str, base: str) -> None:
    branch = f"deps/zellij-v{version}"
    ref = f"refs/heads/{branch}"
    title = f"Update Zellij to {version}"
    count = _output(
        "gh",
        "api",
        "--method",
        "GET",
        f"repos/{repository}/pulls",
        "-f",
        "state=all",
        "-f",
        f"head={owner}:{branch}",
        "--jq",
        "length",
    )
    if int(count):
        print(f"A proposal for Zellij {version} already exists.", flush=True)
        return

    if _output("git", "ls-remote", "origin", ref).strip():
        _output("git", "fetch", "--no-tags", "origin", ref)
        _verify_branch(branch, version, base)
    else:
        _output("git", "switch", "--detach", base)
        _PIN.write_bytes(_updated_pin(_PIN.read_bytes().decode(), version).encode())
        _output("git", "add", "--", str(_PIN))
        _output("git", "commit", "-m", title, "--", str(_PIN))
        _output("git", "push", "origin", f"HEAD:{ref}")

    subprocess.run(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            repository,
            "--base",
            base_branch,
            "--head",
            branch,
            "--title",
            title,
            "--body",
            f"Pin [Zellij {version}](https://github.com/zellij-org/zellij/releases/tag/v{version}). "
            "The standard test workflow installs and verifies the proposed version.",
        ],
        check=True,
    )


def _verify_branch(branch: str, version: str, base: str) -> None:
    # Compare against the original parent, even if the default branch has advanced.
    _, *parents = _output("git", "rev-list", "--parents", "-n", "1", "FETCH_HEAD").split()
    if len(parents) == 1:
        (parent,) = parents
        on_base = (
            subprocess.run(["git", "merge-base", "--is-ancestor", parent, base]).returncode == 0
        )
        change = _output("git", "diff", "--raw", "--no-renames", parent, "FETCH_HEAD").rstrip("\n")
        if on_base and re.fullmatch(
            rf":100644 100644 [0-9a-f]+ [0-9a-f]+ M\t{re.escape(str(_PIN))}", change
        ):
            original = _output("git", "show", f"{parent}:{_PIN}")
            proposed = _output("git", "show", f"FETCH_HEAD:{_PIN}")
            if proposed == _updated_pin(original, version):
                return
    raise ValueError(
        f"Branch {branch} is not the expected pin-only commit; inspect it before rerunning."
    )


def _updated_pin(source: str, version: str) -> str:
    if _version_number(version) <= _pin_version(source):
        raise ValueError(f"{version} must be newer than the existing pin")
    return _PIN_LINE.sub(f'ZELLIJ_VERSION = "{version}"', source)


def _pin_version(source: str) -> tuple[int, ...]:
    pins = _PIN_LINE.findall(source)
    if len(pins) != 1:
        raise ValueError(f"Expected exactly one Zellij version pin in {_PIN}")
    return _version_number(pins[0])


def _version_number(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def _output(*command: str) -> str:
    return subprocess.check_output(command).decode()


if __name__ == "__main__":
    raise SystemExit(main())
