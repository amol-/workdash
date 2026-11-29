"""Shared fake for the ``gh`` boundary that `workdash create` drives.

Issue creation runs ``gh issue create`` plus GraphQL lookups and an ``addSubIssue``
mutation, so unit tests and BDD steps replace ``subprocess.run`` with the same
dispatcher and only vary the known GitHub nodes and failure modes.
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
    next_number: int = 42,
):
    """Return a ``subprocess.run`` replacement recording every gh command issued.

    :param list[list[str]] recorded: Every issued command is appended here.
    :param dict nodes: ``owner/repo#N`` -> ``(__typename, node_id)`` for lookups;
        ``gh issue create`` registers its new issue under ``next_number``.
    :param bool fail_add_sub_issue: Make the ``addSubIssue`` mutation fail.
    :param int next_number: Number the next ``gh issue create`` reports.
    :return: The dispatcher; its ``state`` attribute holds links and closed issues.
    """

    state: dict[str, object] = {"nodes": dict(nodes or {}), "links": [], "closed": []}

    def fake_run(command, **_kwargs):
        command = list(command)
        recorded.append(command)
        nodes_dict = state["nodes"]
        assert isinstance(nodes_dict, dict)
        if command[:3] == ["gh", "api", "graphql"]:
            query = command[-1]
            if "addSubIssue" in query:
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
            url = f"https://github.com/{repo}/issues/{next_number}"
            nodes_dict[f"{repo}#{next_number}"] = ("Issue", f"I_new_{repo}_{next_number}")
            return subprocess.CompletedProcess(command, 0, stdout=f"{url}\n", stderr="")
        if command[:3] == ["gh", "issue", "close"]:
            state["closed"].append(command)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected gh command in a create test: {command}")

    fake_run.state = state
    return fake_run
