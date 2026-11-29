"""Shared fake for the ``gh`` boundary that `workdash create` drives.

Issue creation runs ``gh issue create`` (with the body piped via stdin) plus
GraphQL lookups and an ``addSubIssue`` mutation, so unit tests and BDD steps
replace ``subprocess.run`` with the same dispatcher and only vary the known
GitHub nodes, the per-repository issue numbers, and the failure modes.
"""

from __future__ import annotations

import json
import re
import subprocess


def fake_gh_create_run(
    recorded: list[list[str]],
    *,
    nodes: dict[str, tuple[str, str]] | None = None,
    fail_add_sub_issue: bool = False,
    fail_close: bool = False,
    next_number: int = 42,
    numbers: dict[str, int] | None = None,
):
    """Return a ``subprocess.run`` replacement recording every gh command issued.

    :param list[list[str]] recorded: Every issued command is appended here.
    :param dict nodes: ``owner/repo#N`` -> ``(__typename, node_id)`` for lookups;
        ``gh issue create`` registers its new issue in the same map.
    :param bool fail_add_sub_issue: Make the ``addSubIssue`` mutation fail.
    :param bool fail_close: Make ``gh issue close`` fail.
    :param int next_number: Number the next ``gh issue create`` reports for a
        repository not listed in ``numbers``.
    :param dict numbers: Per-repository next issue number; incremented after
        each ``gh issue create`` in that repository.
    :return: The dispatcher; its ``state`` attribute holds the known nodes, the
        created issues, the links, the closed issues, and every mutation.
    """

    state: dict[str, object] = {
        "nodes": dict(nodes or {}),
        "links": [],
        "closed": [],
        "created": [],
        "mutations": [],
        "numbers": dict(numbers or {}),
    }

    def fake_run(command, **kwargs):
        command = list(command)
        recorded.append(command)
        nodes_dict = state["nodes"]
        assert isinstance(nodes_dict, dict)
        if command[:3] == ["gh", "api", "graphql"]:
            query = command[-1]
            if "addSubIssue" in query:
                state["mutations"].append(query)
                if fail_add_sub_issue:
                    raise subprocess.CalledProcessError(
                        1, command, stderr="GraphQL: could not add the sub-issue"
                    )
                parent_id = re.search(r'issueId: "([^"]+)"', query).group(1)
                sub_id = re.search(r'subIssueId: "([^"]+)"', query).group(1)
                parent = next(ref for ref, node in nodes_dict.items() if node[1] == parent_id)
                child = next(ref for ref, node in nodes_dict.items() if node[1] == sub_id)
                state["links"].append((parent, child))
                payload = {"data": {"addSubIssue": {"clientMutationId": "m1"}}}
                return subprocess.CompletedProcess(
                    command, 0, stdout=json.dumps(payload), stderr=""
                )
            match = re.search(
                r'repository\(owner: "([^"]+)", name: "([^"]+)"\) '
                r"\{ issueOrPullRequest\(number: (\d+)\)",
                query,
            )
            assert match is not None, query
            repo, number = f"{match.group(1)}/{match.group(2)}", int(match.group(3))
            ref = f"{repo}#{number}"
            node = nodes_dict.get(ref)
            if node is None:
                message = (
                    f"Could not resolve to an issue or pull request with the number of {number}."
                )
                raise subprocess.CalledProcessError(1, command, stderr=f"GraphQL: {message}")
            typename, node_id = node
            payload = {
                "data": {
                    "repository": {
                        "issueOrPullRequest": {
                            "__typename": typename,
                            "id": node_id,
                            "url": f"https://github.com/{repo}/issues/{number}",
                        }
                    }
                }
            }
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        if command[:3] == ["gh", "label", "create"]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if command[:3] == ["gh", "issue", "create"]:
            repo = command[command.index("--repo") + 1]
            numbers_dict = state["numbers"]
            assert isinstance(numbers_dict, dict)
            number = numbers_dict.get(repo, next_number)
            numbers_dict[repo] = number + 1
            url = f"https://github.com/{repo}/issues/{number}"
            nodes_dict[f"{repo}#{number}"] = ("Issue", f"I_new_{repo}_{number}")
            # The issue body is piped via stdin (`--body-file -`), not argv.
            if "--body" in command:
                body = command[command.index("--body") + 1]
            else:
                body = kwargs.get("input")
            state["created"].append(
                {
                    "repo": repo,
                    "number": number,
                    "title": command[command.index("--title") + 1],
                    "body": body,
                    "url": url,
                    "command": command,
                }
            )
            return subprocess.CompletedProcess(command, 0, stdout=f"{url}\n", stderr="")
        if command[:3] == ["gh", "issue", "close"]:
            state["closed"].append(command)
            if fail_close:
                raise subprocess.CalledProcessError(1, command, stderr="403: close failed too")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected gh command in a create test: {command}")

    fake_run.state = state
    return fake_run
