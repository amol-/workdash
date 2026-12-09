# Director's guide

## Setup before disconnecting

From the repository root on Linux, install Git, Zellij, ffmpeg and ffprobe, and
[uv](https://docs.astral.sh/uv/). Run `uv sync --extra test` and
`uv pip install --python .venv/bin/python --reinstall . pillow` to provision the
uv cache, then run `uv run python site/generate.py --setup` to install agg. The
fixture command forces uv offline and fails if its cache is incomplete; it never
downloads missing dependencies. Keep the same HOME and uv cache when offline.
The fixture WAV is synthetic speech generated with eSpeak, not a production voice.

## Offline fixture rehearsal

Choose a new private run directory outside the checkout with an existing parent:

```sh
uv run --offline python video/generate.py fixture --run-dir /safe/runs/rehearsal --agg "$HOME/.cache/workdash-site-capture/agg-1.5.0"
```

This captures the isolated demo dashboard, applies the supplied edit and WAV,
renders `rehearsal.mp4`, and writes captions in `edit/narration/captions.srt`
and the private `review/` package including `qc.json`. The video is visibly
TEST/REHEARSAL and is not production material. Export rejects this capture even
if privacy is attested. Do not publish it as a production video.

## First video: approved dashboard scope

For the first video, the owner approved an isolated GitHub account and CLI
configuration with a temporary Workdash configuration that lists only the demo
repository, rather than a repository-restricted credential. Use a clean recording
environment and review the footage for unrelated projects and private information.
The configuration limits dashboard visibility, not access to other repositories.

Set `GH_CONFIG_DIR` to the isolated GitHub CLI configuration and verify `gh api
user` and access to the demo repository before capture. Do not copy or print
credentials. A separate configuration does not restrict token access.

## First video: demo issue

Title: **Make release artifacts inspectable and enforceable offline**

```markdown
We need to review and protect release artifacts across a build pipeline.
Today, `treeproof list` shows the files in a directory, but its output cannot
be saved as a reliable record or used to enforce release policies.

The workflow should support these outcomes:

- Record a directory as a portable, versioned manifest of relative paths,
  sizes, and SHA-256 digests. Identical artifacts produce identical manifests.
  Document the format so other tools can read it.
- Verify a directory against a saved manifest. Report added, missing, and
  changed files, with distinct exit codes for a match, differences, and
  invalid input. Support both readable output and machine-readable JSON.
- Compare two saved manifests without the original directories. Show changes
  in both human-readable and machine-readable form.
- Let a release owner define path-based rules, such as required files,
  forbidden files, and maximum file sizes. Check those rules locally and
  return useful diagnostics and scriptable exit codes.
- Provide an offline command that summarizes a manifest: file count, total
  size, and the largest files, with deterministic output.

Each outcome should be useful on its own: a team may adopt recording before
verification, or use policy checks without comparing releases. Preserve
`treeproof list` and document the commands and their contracts as they become
available. Consider tackling each independently useful capability separately,
so it can be reviewed and delivered on its own.

Use Python's standard library and synthetic fixtures. Support regular files
only and retain the documented symlink policy. Do not follow paths outside the
given root. No network service, signatures, or archive extraction.
```

Do not seed child issues or prescribe a breakdown; the agent decides whether
and how to split the work.

## Production workflow

1. Prepare a disposable, isolated environment and isolated GitHub account and configuration.
   Verify the target dashboard identity and repository scope, endpoint permissions,
   CI triggers and enabled pytest step, safe CI and agent configuration,
   approval policy, and the baseline's actual before-state. The manifest attestations
   are declarations, not verification. Follow the manifest and preflight details in
   [README.md](README.md#video-preflight).
2. Validate and preflight the reviewed recipe with its approved manifest and explicit
   repository allowlist. Resolve every failure before recording; preflight executes
   baseline tests and the approved command. Obtain the required checkpoint and merge
   approvals. Capture into a fresh private directory using `capture ... --live` as
   documented in [README.md](README.md#video-capture). Never use rehearsal data as live.
3. Review the entire raw capture and evidence in context, including omissions and
   ordering. Write and review an EDL; run `edit`, then prepare matching WAV narration
   and run `narrate`. Review narration and captions for accuracy and timing. Run
   `inspect`, `review`, and `quality` as documented in [README.md](README.md).
4. Inspect **every frame and all audio** of the production inspection for secrets,
   personal information, and privacy concerns. Have an authorized reviewer explicitly
   approve audiovisual quality, narration, captions and the final cut. A contact sheet,
   quality report, passing checks, or an attestation is not a substitute. Correct any
   issue and repeat inspection and approvals after changes.
5. Only after approval run `export ... --privacy-reviewed`, using the pinned agg and
   font described in the README. Verify the resulting video and captions before any
   separately authorized publication. Raw recordings and review files stay private.

## First video: private handoff

The revised launch cut follows one parent issue through native sub-issues,
concurrent coding panes, pull-request analysis and diff, agent review, and a
live feature check. It is edited across takes. The review finding is a real
inline GitHub comment; a separate agent review is also shown. The demo pull
requests remain unmerged.

Keep the review MP4, captions, transcript, edit timeline, thumbnail, and release
checklist together outside the repository. Keep the raw recordings private. The
review cut is not cleared for publication until the production review above is
complete.

For a durable private regeneration bundle, preserve the original deliverables,
editable timeline and renderer, every referenced raw recording, and the required
fonts and pinned tools or verifiable dependency hashes. Use local relative source
paths, record provenance and any simulated elements, and document an offline rebuild
into a fresh output directory so neither originals nor stale clip caches are reused.
Keep the bundle owner-only and outside the repository; exclude credentials, verify
its checksums, and test the rebuild and captions before relying on it. Raw recordings
and regenerated outputs still require privacy and audiovisual review before release.

## Troubleshooting and cleanup

If setup fails offline, reconnect only to provision the uv cache and required tools,
then disconnect and retry with a **new** run directory. Check ffmpeg, ffprobe, Zellij,
agg and Pillow availability; see command errors and the stage-specific README. A
failed capture retains partial private artifacts and cannot be edited as complete.
Existing output directories are never overwritten. Do not weaken safety checks or
use a rehearsal preview for a production privacy attestation.

After reviewing the files, remove only the specific private run directory you created
(e.g. `rm -rf -- /safe/runs/rehearsal` after verifying that exact path). Preserve any
required approved records according to your organization's policy. Do not remove other
sessions, caches, or worktrees. Confirm the capture's owned processes have exited.
