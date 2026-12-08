# Video capture

`python video/generate.py capture video/scenarios/rehearsal.json --run-dir /safe/runs/rehearsal --rehearsal` rehearses the
pipeline offline against the isolated `site/capture` fixture world and labels every artifact `TEST/REHEARSAL`. `python
video/generate.py capture RECIPE --run-dir /safe/runs/first --live --sandbox /path/to/manifest.json --allow-repo owner/repo`
records one persistent real Zellij session across all scenes: `raw/session-01.cast` (asciicast v2) plus timestamped
`raw/timeline.jsonl` and `raw/evidence.jsonl` journals are streamed to disk incrementally, and a failed step exits nonzero
while keeping a valid partial recording and a `partial` run manifest. Live capture requires the approved sandbox manifest, a
fresh run directory inside its `output_dir` and a loopback `WORKDASH_HOST`. It starts the dashboard in its owned session and checks its session identity before each step; a rehearsal run can never be exported as live.
Validation and preflight never execute capture steps.

# Video preflight

The owner approved a demo-only Workdash configuration as the privacy boundary for
the first video; see the [director's guide](DIRECTOR.md#first-video-approved-dashboard-scope).
Use an isolated GitHub account and configuration; dashboard scope does not restrict credential access.

`python video/generate.py validate video/scenarios/first.json --sandbox /path/to/manifest.json` checks the versioned,
non-executable recipe. `python video/generate.py preflight video/scenarios/first.json
--sandbox /path/to/manifest.json --allow-repo owner/repo` also checks the explicit
repository allowlist, tools on PATH and local baseline. Validation requires a manifest for baseline CLI steps and checks their exact approved argv; it does not validate the rest of the manifest or enforce repository scope. Validation runs no recipe commands; preflight runs the approved baseline command.
Run `uv sync --extra test` and use `uv run python` for preflight to make the
repository's Workdash and PyYAML dependencies available to the invoking interpreter.

Preflight requires `safety_attestations` in the manifest, with each of these keys set to JSON `true`: `isolated_environment_and_account` (disposable isolated environment and isolated GitHub account and configuration), `effective_endpoint_permissions` (effective grants sufficient for the required endpoints), `ci_safety_and_viability` (safe CI with pull-request and base-branch push triggers and an enabled pytest step), and `target_dashboard_scope` (the target dashboard identity and repository scope are approved). These are director declarations, not independently verified facts; review them before declaring them. Missing or false declarations fail preflight and no capture is started.

The manifest is JSON with exactly these fields: `safety_attestations` (the director declarations above), `version` (1), `repo` (owner/name),
`parent_issue` (owner/name#number), `expected_owner` (matching the repository owner),
`expected_login` (GitHub login),
`approval_policy` (non-empty description), `agent` (Workdash agent name),
`agent_executable` (its configured launch executable), `baseline_dir`
(absolute checkout path), `baseline_sha` (full commit SHA), `base_branch`, and
`output_dir` (absolute path outside the checkout), `isolated_home` (the director-approved absolute HOME directory, matching the actual HOME), `baseline_command` (the explicitly approved literal argv for a baseline CLI step), `baseline_fixture` (a relative path appearing in that argv), and `baseline_expected_text` (nonempty literal text expected in command stdout). The baseline must be clean,
checked out on that branch and have the named commit and a matching GitHub origin. Paths must not contain `..` or traverse symlinks. The effective Workdash configuration must be valid, select exactly the manifest repository, use an approved todo repository, and have no extra listeners. The configured agent launch executable, Git, declared tools, and executables used by recipe commands must be available on PATH. The manifest contains no credentials. Declaring `isolated_home` is the director's attestation that the HOME is isolated, not independent proof of isolation; the director must verify it. Preflight rejects an undeclared, mismatched, nonexistent, root, or symlink-traversing HOME.

Preflight runs `.venv/bin/python -B -m pytest -o addopts= -q -p no:cacheprovider` in the baseline (which executes repository code), with only PATH and a temporary HOME in its environment, ignoring configured pytest addopts, then runs the approved baseline command with the same environment and rejects changes to tracked or untracked files. Tests can access files and modify ignored files or other accessible files without detection; use a disposable, isolated baseline and environment.
The baseline must have its project and test dependencies installed in that environment. Preflight
checks executable version commands and at least 1 GiB free in the existing output parent,
and parses CI workflows with PyYAML (`pip install PyYAML`). It requires a workflow file and
rejects detectable secret references, `pull_request_target`, and explicit write permissions.
It does not interpret triggers or jobs, verify effective default permissions, or establish that
workflows run, execute tests, or are safe. The director must manually verify that CI triggers on pull requests and base-branch pushes and has an enabled pytest step. Preflight checks the authenticated login and the approved repository’s reported pull/push permissions using read-only GitHub API calls. Use an isolated GitHub account and configuration with access to the approved repository. The demo-only dashboard configuration does not restrict the credential's access to other repositories. These reported permissions do not prove the credential's effective grants for specific endpoints or access under organization and branch policies; the director must verify those separately. The approval policy is not verified or enforced. Isolation, CI workflow test
execution and viability, CI safety, and agent safety remain unverified. The local Workdash
configuration does not establish the repository scope of the dashboard. The director must verify
the configuration and scope before capture. Live capture rejects an existing server belonging to another session. Passing local checks is not authorization
for capture. For the first video, passing tests do not establish that the Treeproof package,
list command, or synthetic fixture provide the required before-state. The director must verify
that baseline behavior before capture. No capture is started.

A non-Workdash CLI step must exactly match the manifest’s `baseline_command`. Its argv is
literal, uses no shell, variables, absolute paths or parent traversal, and is scoped to the
validated baseline checkout. Preflight checks that its executable is a regular executable file within `.venv/bin` and the fixture path exists within the baseline, without following symlinks. It runs the command without a shell, requires a successful exit and checks that stdout contains the expected text without displaying output. This does not establish full listing semantics or fixture contents; the director must verify them before capture. The first recipe requires `["treeproof", "list",
"examples/release"]` as the approved baseline command.
CLI steps allow `workdash list --refresh --json`, `workdash ready ISSUE --json`,
and `workdash autodispatch ISSUE --agent AGENT`. ISSUE may be `${parent_issue}`
or a literal issue in the approved repository; AGENT may be `${agent}` or an
Workdash agent name matching the manifest. Arguments are separate argv elements, never shell commands.

Checkpoint `requirements` name evidence the director must obtain, not actions performed
by preflight. Each requirement has a lowercase `id` and a non-empty, director-readable
`condition`. The director must review checkpoint prose; validation does not verify its
meaning. Preflight cannot verify that evidence exists, that a merge is authorized,
or that capture is safe.

### Declarative capture actions

Recipe version 1 can describe `keys` (one printable character), `wait_screen`
(`contains`, `timeout`), `wait_evidence` (`probe: native_children`,
`subject: ${parent_issue}`, `min_count`, `timeout`), and `focus_pane` (`pane`:
`dashboard` or `agent`). Timeouts are positive seconds within the recipe's step
limit. `hold` specifies `seconds`; `operator_pause` specifies a `prompt` and requires
operator input; `workdash_write` specifies the `agent` pane, `message`, and
`attribution` (`human` or `scripted operator`). Agent focus and write steps may specify
`pane_title` with the exact `code_` pane title to select among multiple live agent panes
in the recorded session; without it, the agent pane must be unique. These actions are validated only; validation and preflight do not execute
or authorize capture.

`wait_ready` declares a bounded dashboard readiness wait. An `autodispatch` CLI
step with `--json` may declare `bind: session`; a later `wait_evidence` with
`probe: autodispatch_session` can reference `${session.id}`. Bindings are unique,
refer only to earlier JSON autodispatch results, and expose only the session ID;
other fields and forward references are rejected. This is a declarative contract,
not an implemented probe or capture runner.

# Offline edit planning

`python video/generate.py edit EDL.json --run-dir /safe/runs/first` checks the capture's original SHA-256 list and writes a new `edit/` directory; it never runs Workdash, contacts the network, renders, or exports. The run must be complete enough to have its capture checksum list. Existing edits are not overwritten. The copied EDL, capture hashes, checksum-list hash, source/output timing map and narration are retained; rehearsal mode and label remain attached. Planning alone does not authorize production export.

A beat after the first may declare `"section_transition":{"fade":0.5}` to mark an editorial section boundary and fade in from black over that many output seconds. The duration must be positive, at most one second, and no longer than the incoming beat including its hold. The rehearsal renderer fades the incoming terminal image from black without changing beat timing; labels and overlays remain visible. Without a declaration the transition is a hard cut. Section boundaries are never inferred from beats, scenes, cuts, or previews.

The strict JSON version 1 format is `{"version":1,"reviewed":true,"beats":[...]}`.
`reviewed` declares manual review, not automated truth verification. Each beat has `id`,
`source` (`session-01`), `in` and `out` (`{"marker":"id","offset":0}` in seconds), `speed`
(at least 1), `hold` (nonnegative), `narration`, `evidence` (1-based evidence journal lines),
and `preview` (boolean). Markers must be unique and ranges must exist. A cold open shown
before earlier footage is supported when marked as a preview; arbitrary later reordered
previews may be rejected.

Narration is an empty string, `{"observation": N}` for the complete recorded JSON observation,
or `{"observation": N, "text": "director narration"}` for nonempty director-authored narration.
The observation must reference a listed probe, CLI output or attributed write. Alternatively,
`{"nonfactual":true,"text":"..."}` declares nonfactual narration without an observation;
other unreferenced narration is rejected.

The director must correctly classify narration as factual or nonfactual; factual text requires
an observation, and the tool does not verify the classification. References and review do not
establish truth: the director must assess narration against the evidence in context.

Optional `crop` is a normalized rectangle (`x`, `y`, `width`, `height`). Optional `overlays`
contain `type` (`key`, `title`, `lower-third`, or `callout`), `observation` (a listed
observation line), output-relative `start` and `end`, and normalized rectangle fields.
Alternatively, replace `observation` with `"nonfactual":true` and nonempty `text` for a
director-declared nonfactual overlay.

Optional nonempty overlay `text` supplies director-authored content; otherwise text is generated
from the entire observation. The director must assess its semantic truth against the evidence
in context; references and review do not verify it. Rectangles must fit within the unit frame,
and overlay times within the beat including its hold. Other fields and edit types are rejected.
Speed-ups receive an elapsed-time label in the plan.

The timing map records motion and hold separately, reports cuts as source intervals not selected by any beat (including previews), and labels speed compression with the measured source elapsed seconds. It rejects partial captures and captures with timeline interruptions/timeouts or nonzero journaled CLI/write results; timestamp coverage does not establish that a failure is visible. Journals do not establish all failures or their significance. Recorded observations are not proof of truth or context: probes and command output can be misleading, so human review must assess observations in context. A preview declaration does not make an edit truthful; the director must review the full recording and evidence, including omitted material and ordering. Any later renderer must preserve observation labels, display compression and preview labels, honor holds and rehearsal restrictions, reconstruct terminal state and perform its own export and privacy checks.

Optional `highlights` is a list of rectangles in zero-based terminal cells: each has integer `column`, `row`, `width`, and `height`, and output-relative `start` and `end` seconds within the beat including its hold. Rectangles must fit the cast header's recorded width and height; highlights are rejected if geometry is missing or the recording contains a resize. Optional `pan_zoom` has output-relative `start` and `end` within the beat and `from` and `to` normalized rectangles, each with `x`, `y`, `width`, and `height` bounded by the unit frame. Highlights render as cell-aligned outlines; they do not prove that the selected cells contain the intended content. Pan/zoom is retained in the timing plan and rendered in rehearsal previews.

# Offline narration

`python video/generate.py narrate NARRATION.json --run-dir /safe/runs/first` validates `edit/timeline.json` against the saved reviewed EDL and writes `edit/narration/phrases.json` plus phrase-level `edit/narration/captions.srt`; this stage is offline and does not render or mix audio. Existing narration output is never overwritten.

Narration JSON is strict version 1: `{"version":1,"beats":[...]}`. Beats must be in the same order as the reviewed timing plan and use `{"id":"...","phrases":[...]}`. Each phrase is `{"caption":"...","spoken":"...","clip":{"wav":"relative/path.wav"}}` or `{"caption":"...","spoken":"...","clip":{"kokoro":{"voice":"...","speed":1.0}}}`. `caption` text must concatenate to the beat's reviewed narration text; `spoken` stays separate for pronunciation. Kokoro treats `spoken` as normal text by default; set `"is_phonemes":true` in the Kokoro request to supply phonemes directly. Relative WAV paths are resolved relative to the narration JSON; prepared clips are referenced by absolute path and must remain accessible for inspection and export. Clip duration is measured from WAV headers (`wave` stdlib), phrases are placed consecutively at beat output time (including hold), and narration is rejected when phrases run past beat end. Captions are phrase-level only; no estimated word alignment is produced.

Older prepared narration may contain clip paths relative to the directory where narration was prepared. If inspection or export reports an invalid WAV clip after changing directories, run it from that original directory, or remove `edit/narration/` and run `narrate` again with the original narration JSON and accessible clips. The original directory cannot be recovered from the prepared plan.

Kokoro synthesis is pinned to `kokoro-onnx==0.4.9` with the official `thewh1teagle/kokoro-onnx` `model-files-v1.0` artifacts: `kokoro-v1.0.onnx` and `voices-v1.0.bin`. Pre-provision both files in `edit/speech-cache/` (or `--cache-dir`) before offline narration; narration never downloads model files. Speech clips are cached by spoken text and input mode plus voice/speed/model settings under that same cache directory. Tests should use supplied WAV clips and must not download models.

# Rehearsal rendering

Install Pillow (`uv run --with pillow python ...`) and provide ffmpeg on PATH and an agg executable. `python video/generate.py render --run-dir /safe/runs/first --output /safe/runs/preview.mp4 --agg /path/to/agg` revalidates the capture, EDL and timing plan before rendering an offline, visibly labelled TEST/REHEARSAL preview. It replays prior terminal output at each cut, shows measured elapsed time for compressed footage, and supports hard cuts and holds. Timed titles, lower-thirds, callouts and key overlays are rendered in rectangles relative to the terminal area; observation-backed text is labeled. Crop and pan/zoom frame the terminal area, scaling the selected normalized rectangle to its original size. Pan/zoom interpolates between its rectangles at beat-relative output times, including holds, and remains at its endpoints before and after the declared interval. Overlays and observation labels remain fixed on the output terminal area. Crop with pan/zoom, or either framing operation with highlights, is rejected rather than ambiguously composed. Text is displayed exactly as supplied without automatic wrapping; text that does not fit, overlapping overlays or highlights, unsampled overlays, highlights or pan/zoom, subpixel framing, fades without an intermediate 30-fps sample, and terminal resizes are rejected. When prepared narration is present, the preview includes its measured WAV audio; this is not a production export. Output is 1280x720 with aspect ratio preserved and timing sampled at 30 frames per second; a beat with no sample is rejected and must be extended.

# Production export

With Pillow, ffmpeg with libx264, and agg installed, run `python video/generate.py export --run-dir /safe/runs/first --output /safe/runs/production.mp4 --agg /path/to/agg --privacy-reviewed`. Before providing `--privacy-reviewed`, run `python video/generate.py inspect --run-dir /safe/runs/first --output /safe/runs/inspection.mp4 --agg /path/to/agg` and visually inspect every frame and listen to all audio for secrets, personal information, and other privacy findings; do not attest if anything is unsafe. The private inspection uses the same production composition and 30 fps sampling, but is not for publication. Repeat inspection after any capture or edit change; the declaration is not bound to an inspection. The rehearsal preview uses different rendering assets and must not be used for privacy attestation. This declaration is not automated detection or proof of privacy. Raw recordings and the edit remain private; the MP4 contains checksum-list and EDL hashes for provenance, not raw journals. The offline export revalidates the saved plan and source checksums, requires a complete live capture, refuses rehearsal or existing outputs, and produces 1920x1080 30 fps H.264 with 48 kHz AAC narration from the prepared phrase plan. It applies two-pass loudness normalization to narration, includes silent AAC when there is no narration, and checks stream durations against the edit; captions remain a separate SRT. Edits with narration require the `narrate` stage before inspection and export; prepare it again after changing the edit or clip durations. The labelled 1280x720 30 fps rehearsal preview remains separate. Playback and visual quality still require human review before publication.

Before going offline, install the production font from the [Ubuntu fonts-dejavu-mono 2.37-8 package](https://archive.ubuntu.com/ubuntu/pool/main/f/fonts-dejavu/fonts-dejavu-mono_2.37-8_all.deb) (package SHA-256 `8a599d6553307db7ecb795d2f0e5a301e03234afc75c7358b0ba43466454c89a`): verify the package checksum, extract it with `dpkg-deb -x PACKAGE DIRECTORY`, and install its `usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf` at `/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf`. Distribution packages with the same version can contain different font bytes. Set up agg and all dependencies before disconnecting; inspection and export do not download them.

Production inspection and export require the Linux x86-64 agg 1.5.0 binary installed by `python site/generate.py --setup` (SHA-256 `59673469d625df6f55c72159c84ffbb7af1348ac379d0e79db43f4b80fb986a3`) and `/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf` with SHA-256 `c805f9436dbc268644c1d9584f01a601a653e028e08fd74b9b949f6cf8304d88`. Both are verified before rendering; agg is restricted to that font, which is also used for labels and overlays. Inspection and export reject unsupported characters in terminal output replayed through the last sampled frame, including characters in terminal control sequences, rather than silently replacing them. Rehearsal previews do not enforce this profile.

# Private visual review evidence

`python video/generate.py review --run-dir /safe/runs/first --video /safe/runs/inspection.mp4` generates a new private `review/` directory with beat and cut frames, a contact sheet, thumbnails and a sanitized evidence summary. The selected 30 fps video must be the matching edit; matching duration alone does not establish provenance. All images can contain sensitive material and require privacy inspection; inspect every frame and listen to all audio before production export. This command does not approve or publish anything, and does not replace the inspection/export gates.

# Private quality report

`python video/generate.py quality --run-dir /safe/runs/first --video /safe/runs/inspection.mp4` writes private `review/qc.json` against the verified edit without overwriting an existing report. It records full-decode, fixed render dimension (1280x720 or 1920x1080) and 30 fps/stream timing checks, plus black (at least 0.1s), silence (at least 0.1s below -50 dB), sample peak, integrated loudness and true-peak measurements as candidates for human judgment, not editorial defects. The video hash identifies the measured file but does not prove it matches the edit; inspect the actual video and audio for privacy and explicitly approve audiovisual quality before release. Both reviews remain pending in the report; automated checks are not approval.

# Complete offline fixture

After preparing dependencies and the uv cache, run `uv run --offline python video/generate.py fixture --run-dir /safe/runs/rehearsal --agg "$HOME/.cache/workdash-site-capture/agg-1.5.0"` for capture through narrated, watermarked preview, captions and private review package. See the [director's guide](DIRECTOR.md) for exact setup, production approvals and safe cleanup; the fixture cannot be exported as production.

Production export also requires `tesseract` with English language data and ffmpeg on PATH. It scans the raw cast and journals both as JSON and decoded strings, then OCRs every frame of the composed production video before linking the output. The offline indicators flag email addresses, common GitHub and AWS access keys, private-key headers, password/secret/token assignments, local/internal URLs, US Social Security number patterns and 13–19 digit payment-card-like numbers. Findings or unavailable tools reject export without printing matched content. These simple indicators and OCR can miss secrets, names, account data and private URLs, and can produce false positives: they supplement, never replace, the mandatory human audiovisual review. Frame extraction needs temporary disk space proportional to the complete video; inspection remains available without these scans.
