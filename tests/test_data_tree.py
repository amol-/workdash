"""Data tree path derivation."""

import pytest

from workdash.data_tree import repo_data_dir


def test_repo_data_dir_keeps_real_github_names_raw(tmp_path):
    assert repo_data_dir(tmp_path, "owner/.github") == tmp_path / "owner" / ".github"
    assert repo_data_dir(tmp_path, "owner/repo.name") == tmp_path / "owner" / "repo.name"


def test_repo_data_dir_maps_dotdot_to_a_safe_token(tmp_path):
    directory = repo_data_dir(tmp_path, "owner/..")

    assert directory == tmp_path / "owner" / "unknown"
    assert directory.is_relative_to(tmp_path)


def test_repo_data_dir_maps_an_embedded_slash_to_a_safe_token(tmp_path):
    assert repo_data_dir(tmp_path, "owner/a/b") == tmp_path / "owner" / "a_b"


def test_repo_data_dir_rejects_a_repo_without_owner_repo_shape(tmp_path):
    with pytest.raises(ValueError, match="owner/repo"):
        repo_data_dir(tmp_path, "not-a-repo")
