---
name: workdash-release-plan
description: Create the GitHub issue tree that plans cutting the next Workdash release (the version after the one currently in pyproject.toml). Load when asked to plan, open, or repeat the release process for a new Workdash version.
---

# Workdash release plan

Cutting a Workdash release is a repeatable procedure: create a small tree of
GitHub issues in `amol-/workdash`, modeled on the 0.7.0 release (umbrella
issue #364 with sub-issues #365 and #366), following `CONTRIBUTING.md`
("Releases" and "Website news") and `.github/workflows/release.yml`.

## Steps

1. Read the current version from `pyproject.toml` (`version = "X.Y.Z"`). The
   next release is the next minor: `X.(Y+1).0` (e.g. 0.6.0 -> 0.7.0).
2. Check that no open umbrella for that version exists yet:
   `gh issue list --repo amol-/workdash --state open --search "Release Workdash X.(Y+1).0 in:title"`
3. Create the umbrella issue in `amol-/workdash`, title
   `Release Workdash X.(Y+1).0`, with the mandatory Goal / Why / References
   sections. Goal: release Workdash X.(Y+1).0 and publish a website news post.
   References: the previous release umbrella issue, `CONTRIBUTING.md`,
   `.github/workflows/release.yml`.
4. Create two sub-issues and link each to the umbrella with the GraphQL
   `addSubIssue` mutation:
   - `Cut the Workdash X.(Y+1).0 release`: identify and track must-ship
     release blockers and wait for them to close before tagging; merge a
     dedicated PR bumping `pyproject.toml` to X.(Y+1).0; tag the merge commit
     `X.(Y+1).0`; verify the release workflow passes, GitHub publishes release
     notes and both package files, and `workdash==X.(Y+1).0` installs from PyPI.
   - `Publish the Workdash X.(Y+1).0 news post`: after the release is cut, add
     `site/news/YYYY-MM-DD-workdash-X.(Y+1).0.md` with the release date and a
     concise summary of user-facing changes, following the Website news workflow.
5. Use `gh` for all GitHub writes. Every issue body uses the Goal / Why /
   References format.

## Linking a sub-issue

```bash
PARENT_ID=$(gh issue view <parent> --repo amol-/workdash --json id --jq .id)
CHILD_ID=$(gh issue view <child> --repo amol-/workdash --json id --jq .id)
gh api graphql -f query='mutation($parent:ID!,$child:ID!){ addSubIssue(input:{subjectId:$parent,subIssueId:$child}){ clientMutationId } }' -f parent="$PARENT_ID" -f child="$CHILD_ID"
```
