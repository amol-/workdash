from gh_work_state_fake import HEAD_SHA, check_run, install_fake_github
from workdash.github_client import GitHubClient


def test_repository_ready_keeps_linked_issue_out_until_pr_needs_work(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2")
    pr = github.add_pull_request("owner/repo#51", closes=("owner/repo#1",))
    github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    now = [100.0]
    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: now[0])
    client = GitHubClient()

    def ready():
        return client.find_ready_work(
            repositories=["owner/repo"],
            github_username="testuser",
            todo_repository="testuser/todos",
        ).items

    assert [(work.item.number, work.action) for work in ready()] == [(2, "implement")]
    now[0] += 30
    assert [(work.item.number, work.action) for work in ready()] == [(2, "implement")]
    pr["checks"][HEAD_SHA] = [check_run("tests", "FAILURE")]
    result = ready()
    assert [(work.item.number, work.action) for work in result] == [
        (1, "fix_ci"),
        (2, "implement"),
    ]
    assert result[0].pull_request.item.number == 51
    pr["checks"][HEAD_SHA] = [check_run("tests")]
    assert [(work.item.number, work.action) for work in ready()] == [(2, "implement")]
    now[0] += 30
    assert [(work.item.number, work.action) for work in ready()] == [(2, "implement")]
