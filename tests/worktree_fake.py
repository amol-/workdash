"""Stub the checkout location for tests focused on what launches in it."""

from pathlib import Path

from workdash.control import session
from workdash.repo_worktree import PreparedWorktree


def install_worktree_fake(monkeypatch, ensure):
    def prepare(*args, git, expected_head=None, **kwargs):
        path = ensure(*args, git=git, **kwargs)
        return PreparedWorktree(Path(path), git, expected_head)

    monkeypatch.setattr(session, "inspection_worktree", ensure)
    monkeypatch.setattr(session, "prepare_worktree", prepare)
