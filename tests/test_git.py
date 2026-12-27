import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from workdash import git as git_module
from workdash.git import BinaryFileError, GitHelper

_FETCH = ["git", "-c", "fetch.hideRefs=worktrees/", "fetch"]


def commit_everything(tmp_path: Path, message: str = "initial") -> str:
    """Initialize the repository at ``tmp_path`` when needed, commit everything, and
    return the new head SHA."""

    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "--all"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", message], cwd=tmp_path, check=True
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    return head.stdout.strip()


def test_unpublished_work_is_absent_when_the_worktree_is_what_github_has(tmp_path: Path) -> None:
    head_sha = commit_everything(tmp_path)

    assert GitHelper().has_unpublished_work(str(tmp_path), head_sha) is False


def test_unpublished_work_includes_an_uncommitted_change(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("committed\n")
    head_sha = commit_everything(tmp_path)
    (tmp_path / "notes.md").write_text("work in progress\n")

    assert GitHelper().has_unpublished_work(str(tmp_path), head_sha) is True


def test_unpublished_work_includes_a_commit_github_does_not_have(tmp_path: Path) -> None:
    pushed_sha = commit_everything(tmp_path)
    commit_everything(tmp_path, "local only")

    assert GitHelper().has_unpublished_work(str(tmp_path), pushed_sha) is True


def test_unpublished_work_includes_an_unadded_file(tmp_path: Path) -> None:
    head_sha = commit_everything(tmp_path)
    (tmp_path / "parser.py").write_text("def parse(tokens):\n    return tokens\n")

    assert GitHelper().has_unpublished_work(str(tmp_path), head_sha) is True


def test_unpublished_work_ignores_workdash_artifacts(tmp_path: Path) -> None:
    head_sha = commit_everything(tmp_path)
    (tmp_path / ".workdash").mkdir()
    (tmp_path / ".workdash" / "PR_REVIEW.md").write_text("review\n")

    assert GitHelper().has_unpublished_work(str(tmp_path), head_sha) is False


def test_worktree_name_preserves_owner_repo_number_shape() -> None:
    assert GitHelper().worktree_name("owner/repo", 42) == "owner_repo_42"


def test_get_repo_root_resolves_from_a_subdirectory(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    nested_dir = tmp_path / "pkg" / "module"
    nested_dir.mkdir(parents=True)

    assert GitHelper().get_repo_root(nested_dir) == tmp_path.resolve()


def test_get_repo_root_rejects_a_non_git_directory(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="Not a git repository."):
        GitHelper().get_repo_root(tmp_path)


def test_get_current_branch_returns_the_checked_out_branch(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "feature"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "initial"], cwd=tmp_path, check=True
    )

    assert GitHelper().get_current_branch(tmp_path) == "feature"


def test_get_current_branch_raises_when_git_fails(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="Failed to determine the current branch."):
        GitHelper().get_current_branch(tmp_path)


def test_repo_from_remote_url_accepts_https_and_ssh_forms() -> None:
    assert GitHelper.repo_from_remote_url("https://github.com/owner/repo.git") == "owner/repo"
    assert GitHelper.repo_from_remote_url("git@github.com:owner/repo.git") == "owner/repo"


def test_fetch_origin_runs_git_fetch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(*args, **kwargs):
        calls.append((args[0], kwargs))
        return subprocess.CompletedProcess(args[0], 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    GitHelper().fetch_origin(tmp_path)

    assert calls[-1] == (
        [*_FETCH, "--prune", "--no-write-fetch-head", "origin"],
        {"cwd": tmp_path, "check": True, "capture_output": True, "text": True},
    )


def test_fetch_origin_reports_git_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fake_run(*args, **kwargs):
        raise subprocess.CalledProcessError(128, args[0], stderr="no such remote")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match=r"Failed to fetch origin.*exit 128"):
        GitHelper().fetch_origin(tmp_path)


def test_fast_forward_default_branch_reports_git_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_run(*args, **kwargs):
        raise subprocess.CalledProcessError(128, args[0], stderr="not a git repository")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(
        RuntimeError, match="Failed to fast-forward the default branch: not a git repository"
    ):
        GitHelper().fast_forward_default_branch(tmp_path)


@pytest.mark.parametrize(
    ("remote_url", "head_repo", "matches"),
    [
        ("https://github.com/Owner/Repo.git", "owner/repo", True),
        ("https://github.com/Owner/Other.git", "owner/repo", False),
        ("https://example.com/Owner/Repo.git", "https://example.com/owner/repo", False),
    ],
)
def test_branch_tracking_verifies_repository_identity(tmp_path, remote_url, head_repo, matches):
    commit_everything(tmp_path)
    subprocess.run(["git", "remote", "add", "origin", remote_url], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/pr-branch", "HEAD"], cwd=tmp_path, check=True
    )
    subprocess.run(
        ["git", "branch", "--set-upstream-to", "origin/pr-branch"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    assert GitHelper().branch_tracks_repository(tmp_path, "pr-branch", head_repo) is matches


def test_git_path_uses_worktree_and_relative_git_path_without_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    worktree = tmp_path / "linked" / "nested"
    exclude = tmp_path / "repo" / ".git" / "info" / "exclude"

    def fake_run(args, **kwargs):
        assert args == ["git", "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"]
        assert kwargs == {"cwd": worktree, "capture_output": True, "text": True, "check": True}
        return subprocess.CompletedProcess(args, 0, stdout=f"{exclude}\n")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert GitHelper().get_git_path("info/exclude", worktree) == exclude


def test_git_path_resolves_common_exclude_from_linked_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    commit_everything(repo)
    worktree = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "feature", str(worktree)], cwd=repo, check=True
    )
    nested = worktree / "nested"
    nested.mkdir()

    git = GitHelper()
    exclude = git.get_git_path("info/exclude", nested)
    assert exclude == repo / ".git" / "info" / "exclude"
    assert git.get_git_path("info/exclude", repo) == exclude
    with exclude.open("a") as file:
        file.write(".workdash/PR_REVIEW.md\n")
    subprocess.run(
        ["git", "check-ignore", "-q", ".workdash/PR_REVIEW.md"], cwd=worktree, check=True
    )


def test_unpublished_generated_file_respects_repository_ignore_rules(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("ignored-output/\n")
    head_sha = commit_everything(tmp_path)
    (tmp_path / "ignored-output").mkdir()
    (tmp_path / "ignored-output" / "cache.bin").write_text("cache")
    assert not GitHelper().has_unpublished_work(tmp_path, head_sha)
    (tmp_path / "generated-output").mkdir()
    (tmp_path / "generated-output" / "cache.bin").write_text("unknown")
    assert GitHelper().has_unpublished_work(tmp_path, head_sha)


def test_get_file_diff_rejects_binary_working_tree_content(tmp_path: Path) -> None:
    commit_everything(tmp_path)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=tmp_path, check=True)
    (tmp_path / "blob.wasm").write_bytes(b"\x00asm\x99\x98\xff")

    with pytest.raises(BinaryFileError):
        GitHelper().get_file_diff("blob.wasm", "main", tmp_path)


def test_get_file_diff_rejects_binary_content_at_the_merge_base(tmp_path: Path) -> None:
    (tmp_path / "blob.wasm").write_bytes(b"\x00asm\x99\x98")
    commit_everything(tmp_path)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=tmp_path, check=True)
    (tmp_path / "blob.wasm").write_bytes(b"\x00asm\x99\x98\xff")

    with pytest.raises(BinaryFileError):
        GitHelper().get_file_diff("blob.wasm", "main", tmp_path)


def test_get_file_diff_rejects_nul_bytes_that_decode_as_utf8(tmp_path: Path) -> None:
    commit_everything(tmp_path)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=tmp_path, check=True)
    (tmp_path / "blob.wasm").write_bytes(b"\x00asm\x01\x02\x03")

    with pytest.raises(BinaryFileError):
        GitHelper().get_file_diff("blob.wasm", "main", tmp_path)


def test_get_file_diff_allows_nul_bytes_beyond_git_binary_scan_window(tmp_path: Path) -> None:
    commit_everything(tmp_path)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=tmp_path, check=True)
    # Git only inspects the first 8000 bytes for NUL; a later NUL stays text.
    (tmp_path / "notes.txt").write_bytes(b"a" * 9000 + b"\x00" + b"b" * 100)

    old_content, new_content = GitHelper().get_file_diff("notes.txt", "main", tmp_path)
    assert new_content == "a" * 9000 + "\x00" + "b" * 100


@pytest.mark.parametrize("linked", [False, True], ids=["main", "linked"])
def test_local_pull_ignores_another_worktrees_invalid_head(tmp_path, monkeypatch, linked):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    version = git(tmp_path, "version").split()[2].split(".")
    if tuple(map(int, version[:2])) < (2, 41):
        pytest.skip("requires Git fetch connectivity checks to honor fetch.hideRefs")
    origin, main = tmp_path / "origin", tmp_path / "main"
    origin.mkdir()
    commit_everything(origin)
    git(tmp_path, "clone", str(origin), str(main))
    checkout = main
    if linked:
        checkout = tmp_path / "linked"
        git(main, "worktree", "add", "--track", "-b", "issue-42", str(checkout), "origin/main")
    other = tmp_path / "other"
    git(main, "worktree", "add", "--detach", str(other))
    helper = GitHelper()
    other_head = helper.get_git_path("HEAD", other)
    original_head = other_head.read_bytes()
    missing_head = b"1" * len(original_head.strip()) + b"\n"
    (origin / "published").write_text("remote edit\n")
    published = commit_everything(origin, "remote edit")
    run = subprocess.run

    def invalidate_other_head_after_fetch(command, **kwargs):
        result = run(command, **kwargs)
        if command == [*_FETCH, "origin"] and kwargs["cwd"] == checkout and result.returncode == 0:
            other_head.write_bytes(missing_head)
        return result

    monkeypatch.setattr(subprocess, "run", invalidate_other_head_after_fetch)
    try:
        helper.pull_ff_only(checkout)
        assert other_head.read_bytes() == missing_head
        assert git(checkout, "rev-parse", "HEAD") == published
        assert (checkout / "published").read_text() == "remote edit\n"
    finally:
        other_head.write_bytes(original_head)


def test_pull_fast_forwards_dirty_checkout_with_global_rebase_autostash(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    git(tmp_path, "config", "--global", "pull.rebase", "true")
    git(tmp_path, "config", "--global", "rebase.autostash", "true")
    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    origin.mkdir()
    middle = "unchanged context\n" * 10
    (origin / "notes").write_text(f"local before\n{middle}remote before\n")
    commit_everything(origin)
    git(tmp_path, "clone", str(origin), str(checkout))
    (checkout / "notes").write_text(f"local edit\n{middle}remote before\n")
    (origin / "notes").write_text(f"local before\n{middle}remote edit\n")
    published = commit_everything(origin, "remote edit")

    GitHelper().pull_ff_only(checkout)

    assert git(checkout, "rev-parse", "HEAD") == published
    assert (checkout / "notes").read_text() == f"local edit\n{middle}remote edit\n"
    assert git(checkout, "status", "--porcelain") == "M notes"


def test_pull_fast_forwards_with_a_global_fetch_mapping_into_the_checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    origin.mkdir()
    commit_everything(origin)
    git(tmp_path, "clone", str(origin), str(checkout))
    git(checkout, "config", "--global", "remote.origin.fetch", "+refs/heads/main:refs/heads/main")
    git(checkout, "config", "--global", "branch.main.merge", "refs/heads/main")
    (origin / "published").write_text("remote update\n")
    published = commit_everything(origin, "remote advance")
    refused = subprocess.run(["git", "fetch"], cwd=checkout, capture_output=True, text=True)
    assert refused.returncode != 0

    GitHelper().pull_ff_only(checkout)

    assert git(checkout, "rev-parse", "HEAD") == published
    assert git(checkout, "rev-parse", "origin/main") == published
    assert (checkout / "published").read_text() == "remote update\n"
    assert git(checkout, "status", "--porcelain") == ""


@pytest.mark.parametrize("exclude_side", [False, True])
def test_pull_honors_head_upstream_with_an_unrelated_local_mapping(
    tmp_path, monkeypatch, exclude_side
):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    origin.mkdir()
    commit_everything(origin)
    git(tmp_path, "clone", str(origin), str(checkout))
    git(checkout, "config", "branch.main.merge", "HEAD")
    git(checkout, "config", "remote.origin.fetch", "HEAD:refs/remotes/origin/main")
    destination = "main" if exclude_side else "local-side"
    git(
        checkout,
        "config",
        "--add",
        "remote.origin.fetch",
        f"+refs/heads/side:refs/heads/{destination}",
    )
    if exclude_side:
        git(checkout, "config", "--add", "remote.origin.fetch", "^refs/heads/side")
    (origin / "published").write_text("remote update\n")
    published = commit_everything(origin, "remote advance")
    git(origin, "branch", "side")

    GitHelper().pull_ff_only(checkout)

    assert git(checkout, "rev-parse", "HEAD") == published
    assert git(checkout, "rev-parse", "@{upstream}") == published
    assert (checkout / "published").read_text() == "remote update\n"


@pytest.mark.parametrize("local_mapping", ["absent", "included", "excluded"])
def test_pull_updates_a_custom_upstream_ref(tmp_path, monkeypatch, local_mapping):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    origin.mkdir()
    base = commit_everything(origin)
    git(tmp_path, "clone", str(origin), str(checkout))
    git(checkout, "config", "remote.origin.fetch", "+refs/heads/main:refs/custom/main")
    if local_mapping != "absent":
        git(checkout, "config", "--add", "remote.origin.fetch", "+refs/heads/main:refs/heads/main")
    if local_mapping == "excluded":
        git(checkout, "config", "--add", "remote.origin.fetch", "^refs/heads/main")
    git(checkout, "config", "--add", "remote.origin.fetch", "+refs/heads/side:refs/custom/side")
    git(checkout, "update-ref", "refs/custom/main", base)
    if local_mapping != "excluded":
        assert (
            git(checkout, "rev-parse", "--symbolic-full-name", "@{upstream}") == "refs/custom/main"
        )
    published = commit_everything(origin, "remote advance")
    git(origin, "branch", "side", base)

    GitHelper().pull_ff_only(checkout)

    expected = base if local_mapping == "excluded" else published
    assert git(checkout, "rev-parse", "HEAD") == expected
    assert git(checkout, "rev-parse", "refs/custom/main") == expected
    assert git(checkout, "rev-parse", "refs/custom/side") == base


def test_pull_with_local_fetch_mappings_preserves_divergent_and_linked_checkouts(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    origin, checkout, linked = (tmp_path / name for name in ("origin", "checkout", "linked"))
    origin.mkdir()
    base = commit_everything(origin)
    git(tmp_path, "clone", str(origin), str(checkout))
    git(checkout, "worktree", "add", "-b", "issue-42", str(linked))
    (checkout / "unpublished").write_text("local work\n")
    local = commit_everything(checkout, "local work")
    for branch in ("main", "issue-42"):
        git(
            checkout,
            "config",
            "--global",
            "--add",
            "remote.origin.fetch",
            f"+refs/heads/{branch}:refs/heads/{branch}",
        )
    (origin / "published").write_text("remote update\n")
    published = commit_everything(origin, "remote advance")
    git(origin, "branch", "issue-42", published)

    GitHelper().pull_ff_only(checkout)

    assert git(checkout, "rev-parse", "origin/main") == published
    assert git(checkout, "rev-parse", "origin/issue-42") == published
    assert (git(checkout, "rev-parse", "HEAD"), git(linked, "rev-parse", "HEAD")) == (local, base)
    assert (checkout / "unpublished").read_text() == "local work\n"
    assert git(linked, "status", "--porcelain") == ""


def test_pull_uses_configured_tracking_remote(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    origin, checkout, other = (tmp_path / name for name in ("origin", "checkout", "other"))
    origin.mkdir()
    initial = commit_everything(origin)
    git(tmp_path, "clone", str(origin), str(checkout))
    git(tmp_path, "clone", str(origin), str(other))
    git(checkout, "remote", "add", "upstream", str(other))
    git(checkout, "config", "branch.main.remote", "upstream")
    unexpected = commit_everything(other, "unrelated repository update")
    commit_everything(origin, "origin update")

    GitHelper().pull_ff_only(checkout)

    assert git(checkout, "rev-parse", "origin/main") == initial
    assert git(checkout, "rev-parse", "upstream/main") == unexpected
    assert git(checkout, "rev-parse", "HEAD") == unexpected


@pytest.mark.parametrize("operation", ["unpublished-check", "review"])
def test_use_the_configured_fork_head_without_advancing_checkout(tmp_path, operation):
    from workdash.repo_worktree import ReviewCheckout

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    parent = tmp_path / "parent"
    parent.mkdir()
    initial = commit_everything(parent)
    checkout, fork = tmp_path / "checkout", tmp_path / "fork"
    git(tmp_path, "clone", str(parent), str(checkout))
    git(tmp_path, "clone", str(parent), str(fork))
    git(checkout, "remote", "add", "fork", str(fork))
    git(checkout, "config", "branch.main.remote", "fork")
    head = commit_everything(fork, "published fork update")

    helper = GitHelper()
    if operation == "review":
        with ReviewCheckout(checkout, "main", "fork", helper).detached(head) as review:
            assert git(review, "rev-parse", "HEAD") == head
            assert git(review, "branch", "--show-current") == ""
        assert not Path(review).exists()
    else:
        assert not helper.has_unpublished_work(checkout, head, allow_behind=True)
    assert git(checkout, "rev-parse", "HEAD") == initial


def test_pull_logs_fetch_failure_without_raw_git_output(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    origin.mkdir()
    old = commit_everything(origin)
    git(tmp_path, "clone", str(origin), str(checkout))
    stderr_marker = "synthetic-stderr-marker"
    git(checkout, "remote", "set-url", "origin", str(tmp_path / stderr_marker))
    refused = subprocess.run(["git", "fetch"], cwd=checkout, capture_output=True, text=True)
    assert refused.returncode != 0 and stderr_marker in refused.stderr

    GitHelper().pull_ff_only(checkout)

    assert git(checkout, "rev-parse", "HEAD") == old
    assert f"Could not fetch updates for {checkout} (git exit " in caplog.text
    assert "Checkout left unchanged" in caplog.text
    assert stderr_marker not in caplog.text


@pytest.mark.parametrize("multiple", [False, True])
def test_pull_requires_one_merge_candidate(tmp_path, monkeypatch, multiple):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    origin.mkdir()
    old = commit_everything(origin)
    git(tmp_path, "clone", str(origin), str(checkout))
    published = commit_everything(origin, "remote advance")
    if multiple:
        git(origin, "branch", "also-main")
        git(checkout, "config", "--add", "branch.main.merge", "refs/heads/also-main")
    else:
        git(checkout, "config", "--unset-all", "branch.main.merge")

    GitHelper().pull_ff_only(checkout)

    assert git(checkout, "rev-parse", "origin/main") == published
    assert git(checkout, "rev-parse", "HEAD") == old


@pytest.mark.parametrize("recurse", [True, False])
def test_pull_honors_recursive_submodule_checkout(tmp_path, monkeypatch, recurse):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    lib, parent, checkout = (tmp_path / name for name in ("lib", "parent", "checkout"))
    lib.mkdir()
    parent.mkdir()
    old_submodule = commit_everything(lib)
    commit_everything(parent)
    git(parent, "submodule", "add", str(lib), "lib")
    commit_everything(parent, "record submodule")
    git(tmp_path, "clone", "--recurse-submodules", str(parent), str(checkout))
    git(checkout, "config", "submodule.recurse", str(recurse).lower())
    new_submodule = commit_everything(lib, "advance submodule")
    git(parent / "lib", "fetch", "origin")
    git(parent / "lib", "checkout", new_submodule)
    new_parent = commit_everything(parent, "update gitlink")

    GitHelper().pull_ff_only(checkout)

    assert git(checkout, "rev-parse", "HEAD") == new_parent
    assert git(checkout / "lib", "rev-parse", "HEAD") == (
        new_submodule if recurse else old_submodule
    )
    assert git(checkout, "status", "--porcelain") == ("" if recurse else "M lib")


def test_origin_fetch_serializes_shared_writes_from_linked_worktrees(
    tmp_path, observe_lock_contention
):
    from time import monotonic, sleep

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    origin, repo, linked = (tmp_path / name for name in ("origin", "repo", "linked"))
    origin.mkdir()
    commit_everything(origin)
    git(tmp_path, "clone", "-q", str(origin), str(repo))
    git(repo, "worktree", "add", "--detach", str(linked))
    git(repo, "config", "remote.origin.fetch", "+refs/heads/main:refs/custom/main")
    tip = commit_everything(origin, "advance origin")

    fetching, release = tmp_path / "fetching", tmp_path / "release"
    hook = repo / ".git/hooks/reference-transaction"
    hook.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = prepared ] && grep -q "refs/custom/main"; then\n'
        f'  touch "{fetching}"\n'
        f'  while [ ! -f "{release}" ]; do sleep 0.02; done\n'
        "fi\n"
    )
    hook.chmod(0o755)
    git(repo, "config", "--local", "core.hooksPath", str(hook.parent))
    checkout = tmp_path / "issue"
    wait_for_write = observe_lock_contention(
        git_module._repository_locks, (repo / ".git").resolve()
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        fetch = pool.submit(GitHelper().fetch_origin, repo)
        try:
            deadline = monotonic() + 5
            while not fetching.exists() and monotonic() < deadline:
                sleep(0.02)
            assert fetching.exists(), "origin did not write the custom tracking ref"
            create = pool.submit(GitHelper().create_worktree, linked, checkout, "issue", "HEAD")
            assert wait_for_write(), "linked worktree did not contend on the common Git write lock"
        finally:
            release.touch()
        fetch.result(5)
        create.result(5)

    assert git(repo, "rev-parse", "refs/custom/main") == tip
    assert git(checkout, "branch", "--show-current") == "issue"
