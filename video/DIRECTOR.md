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

## Production workflow

1. Prepare a disposable, isolated environment and dedicated, restricted credentials.
   Verify the target dashboard identity and repository scope, endpoint permissions,
   CI triggers and enabled pytest step, safe CI and agent configuration, cost ceiling,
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
