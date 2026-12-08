"""Validate declarative video recipes without running capture commands."""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

MANIFEST_FIELDS = {
    "version",
    "repo",
    "parent_issue",
    "expected_owner",
    "expected_login",
    "approval_policy",
    "agent",
    "agent_executable",
    "baseline_dir",
    "baseline_sha",
    "baseline_command",
    "baseline_fixture",
    "baseline_expected_text",
    "base_branch",
    "output_dir",
    "isolated_home",
    "safety_attestations",
}


def fixture_commands(root, run, agg):
    return [
        [
            "capture",
            str(root / "scenarios/rehearsal.json"),
            "--run-dir",
            str(run),
            "--rehearsal",
        ],
        ["edit", str(root / "fixtures/edl.json"), "--run-dir", str(run)],
        ["narrate", str(root / "fixtures/narration.json"), "--run-dir", str(run)],
        [
            "render",
            "--run-dir",
            str(run),
            "--output",
            str(run / "rehearsal.mp4"),
            "--agg",
            agg,
        ],
        ["review", "--run-dir", str(run), "--video", str(run / "rehearsal.mp4")],
        ["quality", "--run-dir", str(run), "--video", str(run / "rehearsal.mp4")],
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    check = sub.add_parser("validate")
    check.add_argument("recipe")
    check.add_argument("--sandbox")
    pre = sub.add_parser("preflight")
    pre.add_argument("recipe")
    pre.add_argument("--sandbox", required=True)
    pre.add_argument("--allow-repo", action="append", required=True)
    cap = sub.add_parser("capture")
    cap.add_argument("recipe")
    cap.add_argument("--run-dir", required=True)
    cap.add_argument("--sandbox")
    cap.add_argument("--allow-repo", action="append", default=[])
    mode = cap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--rehearsal", action="store_true")
    fixture = sub.add_parser("fixture")
    fixture.add_argument("--run-dir", required=True)
    fixture.add_argument("--agg", required=True)
    edit = sub.add_parser("edit")
    edit.add_argument("edl")
    edit.add_argument("--run-dir", required=True)
    narrate = sub.add_parser("narrate")
    narrate.add_argument("narration")
    narrate.add_argument("--run-dir", required=True)
    narrate.add_argument("--cache-dir")
    render = sub.add_parser("render")
    render.add_argument("--run-dir", required=True)
    render.add_argument("--output", required=True)
    render.add_argument("--agg", required=True)
    inspect = sub.add_parser("inspect")
    inspect.add_argument("--run-dir", required=True)
    inspect.add_argument("--output", required=True)
    inspect.add_argument("--agg", required=True)
    review = sub.add_parser("review")
    review.add_argument("--run-dir", required=True)
    review.add_argument("--video", required=True)
    quality = sub.add_parser("quality")
    quality.add_argument("--run-dir", required=True)
    quality.add_argument("--video", required=True)
    export = sub.add_parser("export")
    export.add_argument("--run-dir", required=True)
    export.add_argument("--output", required=True)
    export.add_argument("--agg", required=True)
    export.add_argument("--privacy-reviewed", action="store_true")
    args = parser.parse_args()
    try:
        if args.action == "fixture":
            root = Path(__file__).resolve().parent
            run = Path(args.run_dir).absolute()
            env = os.environ.copy()
            env["UV_OFFLINE"] = "1"
            env.setdefault(
                "UV_CACHE_DIR",
                str(Path(env.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "uv"),
            )
            for command in fixture_commands(root, run, args.agg):
                result = subprocess.run([sys.executable, __file__, *command], env=env)
                if result.returncode:
                    return result.returncode
            return 0
        if args.action == "quality":
            from quality import measure_quality

            try:
                measure_quality(Path(args.run_dir), Path(args.video))
            except (ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                raise Invalid(f"invalid quality report: {exc}") from exc
            print(
                "Quality report generated; privacy and audiovisual review remain required before release."
            )
            return 0
        if args.action == "review":
            from review import review_recording

            try:
                review_recording(Path(args.run_dir), Path(args.video))
            except (
                ValueError,
                KeyError,
                IndexError,
                TypeError,
                ImportError,
                subprocess.SubprocessError,
            ) as exc:
                raise Invalid(f"invalid review: {exc}") from exc
            print(
                "Private review evidence generated; privacy inspection is required before publication."
            )
            return 0
        if args.action in ("render", "inspect", "export"):
            try:
                from render import render_recording

                render_recording(
                    Path(args.run_dir),
                    Path(args.output),
                    args.agg,
                    production=args.action in ("inspect", "export"),
                    privacy_reviewed=getattr(args, "privacy_reviewed", False),
                    inspection=args.action == "inspect",
                )
            except (
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                ImportError,
                subprocess.SubprocessError,
            ) as exc:
                raise Invalid(f"invalid render: {exc}") from exc
            print(
                "Production export rendered."
                if args.action == "export"
                else "Private inspection rendered; not for publication."
                if args.action == "inspect"
                else "TEST/REHEARSAL preview rendered; not a production export."
            )
            return 0
        if args.action == "edit":
            from editor import edit_recording

            try:
                edit_recording(Path(args.run_dir), Path(args.edl))
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise Invalid(f"invalid edit or capture: {exc}") from exc
            print(
                "Edit prepared; director review is required before rendering or export. "
                "Evidence references and director review do not validate claim truth; "
                "the tool cannot verify whether claims match observations."
            )
            return 0
        if args.action == "narrate":
            from narration import narrate_recording

            try:
                narrate_recording(
                    Path(args.run_dir),
                    Path(args.narration),
                    cache_dir=None if args.cache_dir is None else Path(args.cache_dir),
                )
            except (ValueError, KeyError, TypeError, AttributeError, ImportError) as exc:
                raise Invalid(f"invalid narration: {exc}") from exc
            print("Narration prepared offline with measured clip timing and phrase-level captions.")
            return 0
        recipe = json.loads(Path(args.recipe).read_text())
        validate(recipe)
        if args.action == "capture":
            return _capture(args, recipe)
        if args.action == "preflight":
            manifest = json.loads(Path(args.sandbox).read_text())
            preflight(recipe, manifest, args.allow_repo)
            print(
                "Local checks passed. Safety attestations are director declarations, not independently "
                "verified. The credential access may extend beyond the approved repository. "
                "Unverified: token repository scope, effective GitHub endpoint "
                "grants, isolation (the declared HOME is a director attestation, not proof), "
                "CI workflow test execution and viability, CI safety, agent safety, "
                "approval policy, and target dashboard identity "
                "and repository scope. The director must verify the target dashboard identity and "
                "scope before capture. Baseline listing semantics and fixture contents are unverified; "
                "the director must verify the baseline "
                "before capture. The director must manually verify CI triggers and enabled pytest "
                "execution before capture. Not authorization for capture."
            )
        else:
            baseline_steps = [
                step["argv"]
                for scene in recipe["scenes"]
                for step in scene["steps"]
                if step["type"] == "cli" and not _approved_command(step["argv"])
            ]
            if baseline_steps:
                if not args.sandbox:
                    raise Invalid("baseline command requires sandbox manifest")
                manifest = json.loads(Path(args.sandbox).read_text())
                if (
                    not isinstance(manifest, dict)
                    or set(manifest) != MANIFEST_FIELDS
                    or type(manifest.get("version")) is not int
                    or manifest["version"] != 1
                    or not _baseline_command(manifest.get("baseline_command"))
                    or any(argv != manifest["baseline_command"] for argv in baseline_steps)
                ):
                    raise Invalid("unapproved command")
            print("Recipe accepted.")
    except Invalid as exc:
        print(f"Validation failed: {exc}.")
        return 1
    except (OSError, ValueError, RecursionError):
        print("Validation failed: invalid configuration or unmet prerequisite.")
        return 1
    return 0


class Invalid(ValueError):
    pass


def validate(recipe):
    """Validate the supported version of a non-executable video recipe."""

    def require(condition, message):
        if not condition:
            raise Invalid(message)

    require(
        isinstance(recipe, dict)
        and set(recipe) == {"version", "name", "terminal", "limits", "tools", "scenes"},
        "invalid recipe fields",
    )
    require(type(recipe["version"]) is int and recipe["version"] == 1, "unsupported recipe version")
    require(
        isinstance(recipe["name"], str) and re.fullmatch(r"[a-z][a-z0-9-]*", recipe["name"]),
        "invalid recipe name",
    )
    terminal = recipe["terminal"]
    require(isinstance(terminal, dict) and set(terminal) == {"cols", "rows"}, "invalid terminal")
    require(
        all(type(terminal[k]) is int and 1 <= terminal[k] <= 500 for k in terminal),
        "invalid terminal dimensions",
    )
    limits = recipe["limits"]
    require(
        isinstance(limits, dict)
        and set(limits) == {"run_seconds", "step_seconds", "max_agent_sessions"},
        "invalid limits",
    )
    require(
        all(type(v) is int and 1 <= v <= 86400 for v in limits.values())
        and limits["step_seconds"] <= limits["run_seconds"],
        "invalid limits",
    )
    tools = recipe["tools"]
    require(
        isinstance(tools, list)
        and bool(tools)
        and all(t in ("git", "gh", "zellij", "workdash") for t in tools)
        and len(set(tools)) == len(tools),
        "invalid tools",
    )
    scenes = recipe["scenes"]
    require(isinstance(scenes, list) and bool(scenes), "invalid scenes")
    ids = set()
    bindings = set()
    for scene in scenes:
        require(isinstance(scene, dict) and set(scene) == {"id", "steps"}, "invalid scene")
        require(
            isinstance(scene["id"], str)
            and re.fullmatch(r"[a-z][a-z0-9_]*", scene["id"])
            and scene["id"] not in ids,
            "invalid scene id",
        )
        ids.add(scene["id"])
        require(isinstance(scene["steps"], list) and bool(scene["steps"]), "invalid steps")
        for step in scene["steps"]:
            require(isinstance(step, dict), "invalid step")
            if step.get("type") in ("marker", "checkpoint"):
                if step["type"] == "marker":
                    require(set(step) == {"type", "id"}, "invalid step id")
                else:
                    require(
                        set(step) == {"type", "id", "requirements"}, "invalid checkpoint fields"
                    )
                    requirements = step["requirements"]
                    require(
                        isinstance(requirements, list) and bool(requirements),
                        "invalid requirements",
                    )
                    for item in requirements:
                        require(
                            isinstance(item, dict) and set(item) == {"id", "condition"},
                            "invalid requirement fields",
                        )
                        require(
                            isinstance(item["id"], str)
                            and re.fullmatch(r"[a-z][a-z0-9_]*", item["id"]),
                            "invalid requirement id",
                        )
                        require(
                            isinstance(item["condition"], str)
                            and bool(item["condition"].strip())
                            and "${" not in item["condition"],
                            "invalid requirement condition",
                        )
                require(
                    isinstance(step["id"], str)
                    and re.fullmatch(r"[a-z][a-z0-9_]*", step["id"])
                    and step["id"] not in ids,
                    "invalid step id",
                )
                ids.add(step["id"])
            elif step.get("type") == "keys":
                require(
                    set(step) == {"type", "value"}
                    and isinstance(step["value"], str)
                    and len(step["value"]) == 1
                    and step["value"].isprintable(),
                    "invalid keys",
                )
            elif step.get("type") == "wait_ready":
                require(
                    set(step) == {"type", "timeout"}
                    and type(step["timeout"]) is int
                    and 1 <= step["timeout"] <= limits["step_seconds"],
                    "invalid ready wait",
                )
            elif step.get("type") == "wait_screen":
                require(
                    set(step) == {"type", "contains", "timeout"}
                    and isinstance(step["contains"], str)
                    and bool(step["contains"].strip())
                    and "${" not in step["contains"]
                    and type(step["timeout"]) is int
                    and 1 <= step["timeout"] <= limits["step_seconds"],
                    "invalid screen wait",
                )
            elif step.get("type") == "wait_evidence":
                require(
                    (
                        set(step) == {"type", "probe", "subject", "min_count", "timeout"}
                        and step["probe"] == "native_children"
                        and step["subject"] == "${parent_issue}"
                        and type(step["min_count"]) is int
                        and 1 <= step["min_count"] <= 100
                        or set(step) == {"type", "probe", "subject", "timeout"}
                        and step["probe"] == "autodispatch_session"
                        and isinstance(step["subject"], str)
                        and step["subject"] in {f"${{{name}.id}}" for name in bindings}
                    )
                    and type(step["timeout"]) is int
                    and 1 <= step["timeout"] <= limits["step_seconds"],
                    "invalid evidence wait",
                )
            elif step.get("type") == "focus_pane":
                require(
                    set(step) in ({"type", "pane"}, {"type", "pane", "pane_title"})
                    and step["pane"] in ("dashboard", "agent")
                    and (
                        "pane_title" not in step
                        or (
                            step["pane"] == "agent"
                            and isinstance(step["pane_title"], str)
                            and step["pane_title"].startswith("code_")
                            and "${" not in step["pane_title"]
                        )
                    ),
                    "invalid pane focus",
                )
            elif step.get("type") == "hold":
                require(
                    set(step) == {"type", "seconds"}
                    and type(step["seconds"]) is int
                    and 1 <= step["seconds"] <= limits["step_seconds"],
                    "invalid hold",
                )
            elif step.get("type") == "operator_pause":
                require(
                    set(step) == {"type", "prompt"}
                    and isinstance(step["prompt"], str)
                    and bool(step["prompt"].strip())
                    and "${" not in step["prompt"],
                    "invalid operator pause",
                )
            elif step.get("type") == "workdash_write":
                require(
                    set(step)
                    in (
                        {"type", "pane", "message", "attribution"},
                        {"type", "pane", "message", "attribution", "pane_title"},
                    )
                    and (
                        "pane_title" not in step
                        or (
                            isinstance(step["pane_title"], str)
                            and step["pane_title"].startswith("code_")
                            and "${" not in step["pane_title"]
                        )
                    )
                    and step["pane"] == "agent"
                    and step["attribution"] in ("human", "scripted operator")
                    and isinstance(step["message"], str)
                    and bool(step["message"].strip())
                    and "${" not in step["message"],
                    "invalid attributed write",
                )
            elif step.get("type") == "cli":
                require(
                    set(step) in ({"type", "argv"}, {"type", "argv", "bind"})
                    and (_approved_command(step["argv"]) or _baseline_command(step["argv"])),
                    "unapproved command or unresolved variable",
                )
                if "bind" in step:
                    name = step["bind"]
                    require(
                        step["argv"][:2] == ["workdash", "autodispatch"]
                        and step["argv"][-1] == "--json"
                        and isinstance(name, str)
                        and re.fullmatch(r"[a-z][a-z0-9_]*", name)
                        and name not in bindings
                        and name not in {"repo", "parent_issue", "agent"},
                        "invalid result binding",
                    )
                    bindings.add(name)
            else:
                raise Invalid("invalid step type")


def preflight(recipe, manifest, allowed_repos):
    """Check local facts; isolation and credentials cannot be verified here."""
    validate(recipe)
    baseline, output = _validate_manifest(recipe, manifest, allowed_repos)
    repo = manifest["repo"]
    commands = {
        step["argv"][0]
        for scene in recipe["scenes"]
        for step in scene["steps"]
        if step["type"] == "cli" and _approved_command(step["argv"])
    }
    tools = {
        *recipe["tools"],
        *commands,
        "git",
        "gh",
        "zellij",
        "workdash",
        manifest["agent_executable"],
    }
    for tool in tools:
        if not shutil.which(tool):
            raise Invalid("required tool unavailable")
        try:
            result = subprocess.run([tool, "--version"], capture_output=True, timeout=10)
            if result.returncode or not result.stdout.strip():
                raise Invalid("tool version unavailable")
        except (OSError, subprocess.SubprocessError):
            raise Invalid("tool version unavailable") from None

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    try:
        from workdash.config import load_config
        from workdash.repo_worktree import main_repo_path
    except ImportError:
        raise Invalid("Workdash dependencies unavailable; run uv sync --extra test") from None

    try:
        config = load_config().require_valid()
        if (
            config.repositories != (repo,)
            or config.github_username.lower() != manifest["expected_login"].lower()
            or config.todo_repository not in allowed_repos
            or config.listens
        ):
            raise Invalid("unsafe Workdash configuration")
        if main_repo_path(config.workdir, repo).resolve() != baseline:
            raise Invalid("baseline does not match configured checkout")
        launch = shlex.split(config.agents[manifest["agent"]].launch)
        if not launch or launch[0] != manifest["agent_executable"]:
            raise Invalid("agent launch executable mismatch")
    except Invalid:
        raise
    except (RuntimeError, ValueError, KeyError, TypeError):
        raise Invalid("invalid Workdash configuration") from None

    def git(*args):
        try:
            return subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "-C", str(baseline), *args],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            raise Invalid("baseline unavailable") from None

    if (
        git("rev-parse", "--show-toplevel") != str(baseline)
        or git("rev-parse", "HEAD") != manifest["baseline_sha"]
        or git("branch", "--show-current") != manifest["base_branch"]
        or git("status", "--porcelain")
        or git("remote", "get-url", "origin")
        not in {
            f"https://github.com/{repo}",
            f"https://github.com/{repo}.git",
            f"git@github.com:{repo}.git",
            f"git@github.com:{repo}",
        }
    ):
        raise Invalid("baseline does not match manifest")

    if not output.parent.is_dir() or shutil.disk_usage(output.parent).free < 1024**3:
        raise Invalid("insufficient output disk capacity")
    _check_github(repo, manifest["expected_login"])
    _validate_ci_workflows(baseline)
    _verify_baseline_tests(
        baseline, git, manifest["baseline_command"], manifest["baseline_expected_text"]
    )


def _capture(args, recipe):
    import recorder

    try:
        if args.live:
            if not args.sandbox:
                raise Invalid("live capture requires --sandbox with an approved manifest")
            manifest = json.loads(Path(args.sandbox).read_text())
            baseline_dir, _ = _validate_manifest(recipe, manifest, args.allow_repo)
            try:
                recorder.check_run_dir(
                    args.run_dir,
                    live=True,
                    output_dir=manifest["output_dir"],
                    host=os.environ.get("WORKDASH_HOST"),
                )
            except recorder.CaptureError as exc:
                print(f"Capture rejected before starting a session: {exc}.")
                return 1
            # A private socket dir keeps teardown scoped to the owned capture session.
            with tempfile.TemporaryDirectory(prefix="wdv-") as work:
                env = os.environ.copy()
                # Ambient Zellij variables make the client attach to the
                # director's own session; strip them like the rehearsal world.
                for key in (
                    "ZELLIJ",
                    "ZELLIJ_SESSION_NAME",
                    "ZELLIJ_PANE_ID",
                    "PYTHONPATH",
                    "VIRTUAL_ENV",
                ):
                    env.pop(key, None)
                sockets = Path(work) / "sockets"
                sockets.mkdir()
                env["ZELLIJ_SOCKET_DIR"] = str(sockets)
                recorder.run_capture(
                    recipe,
                    args.recipe,
                    args.run_dir,
                    mode="live",
                    env=env,
                    variables={
                        "${parent_issue}": manifest["parent_issue"],
                        "${agent}": manifest["agent"],
                    },
                    stdin=sys.stdin,
                    cli_baseline={
                        "dir": baseline_dir,
                        "command": manifest["baseline_command"],
                        "env": {
                            "PATH": os.environ.get("PATH", os.defpath),
                            "HOME": manifest["isolated_home"],
                        },
                    },
                )
        else:
            try:
                recorder.check_run_dir(args.run_dir, live=False)
            except recorder.CaptureError as exc:
                print(f"Capture rejected before starting a session: {exc}.")
                return 1
            for scene in recipe["scenes"]:
                for step in scene["steps"]:
                    if step["type"] == "cli" and not _approved_command(step["argv"]):
                        raise Invalid("rehearsal capture only runs approved workdash commands")
            root = Path(__file__).resolve().parent.parent
            sys.path.insert(0, str(root / "site"))
            from capture.world import build

            # Zellij socket paths are limited to 108 bytes, so the rehearsal
            # world lives beside a short scratch directory.
            with tempfile.TemporaryDirectory(prefix="wdv-") as work:
                env = build(root, Path(work) / "world")
                recorder.run_capture(
                    recipe,
                    args.recipe,
                    args.run_dir,
                    mode="rehearsal",
                    env=env,
                    variables={"${parent_issue}": "demo/project#42", "${agent}": "claude"},
                    label=recorder.REHEARSAL_LABEL,
                    stdin=sys.stdin,
                )
    except Invalid as exc:
        print(f"Capture rejected before starting a session: {exc}.")
        return 1
    except recorder.CaptureError as exc:
        print(f"Capture failed: {exc}. Partial recording preserved in {args.run_dir}.")
        return 1
    print(f"Capture complete: {args.run_dir} (mode: {'live' if args.live else 'rehearsal'})")
    return 0


def _validate_manifest(recipe, manifest, allowed_repos):
    if not isinstance(manifest, dict) or set(manifest) - {
        "safety_attestations"
    } != MANIFEST_FIELDS - {"safety_attestations"}:
        raise Invalid("invalid manifest fields")
    attestations = manifest.get("safety_attestations")
    required = {
        "isolated_environment_and_account",
        "effective_endpoint_permissions",
        "ci_safety_and_viability",
        "target_dashboard_scope",
    }
    if not isinstance(attestations, dict) or set(attestations) != required:
        raise Invalid("missing or invalid safety attestations")
    for name in sorted(required):
        if attestations[name] is not True:
            raise Invalid(f"safety attestation required: {name}")
    if type(manifest["version"]) is not int or manifest["version"] != 1:
        raise Invalid("unsupported manifest version")
    repo = manifest["repo"]
    if (
        not isinstance(repo, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
        or repo not in allowed_repos
    ):
        raise Invalid("repository not approved")
    if (
        not isinstance(manifest["expected_owner"], str)
        or manifest["expected_owner"].lower() != repo.split("/")[0].lower()
    ):
        raise Invalid("invalid expected owner")
    if not isinstance(manifest["expected_login"], str) or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", manifest["expected_login"]
    ):
        raise Invalid("invalid expected login")
    if (
        not isinstance(manifest["approval_policy"], str)
        or not manifest["approval_policy"].strip()
        or "${" in manifest["approval_policy"]
    ):
        raise Invalid("invalid approval policy")
    if not isinstance(manifest["parent_issue"], str) or not re.fullmatch(
        re.escape(repo) + r"#[1-9][0-9]*", manifest["parent_issue"]
    ):
        raise Invalid("invalid parent issue")
    if not _baseline_command(manifest["baseline_command"]):
        raise Invalid("invalid baseline command")
    expected = manifest["baseline_expected_text"]
    if not isinstance(expected, str) or not expected.strip() or "${" in expected:
        raise Invalid("invalid baseline expected text")
    fixture = manifest["baseline_fixture"]
    if (
        not isinstance(fixture, str)
        or fixture not in manifest["baseline_command"][1:]
        or not fixture
        or fixture.startswith("/")
        or ".." in Path(fixture).parts
    ):
        raise Invalid("invalid baseline fixture")
    for scene in recipe["scenes"]:
        for step in scene["steps"]:
            if step["type"] != "cli":
                continue
            if not _approved_command(step["argv"]) and step["argv"] != manifest["baseline_command"]:
                raise Invalid("unapproved command")
            if step["argv"][0] == "workdash" and step["argv"][1] in ("ready", "autodispatch"):
                issue = step["argv"][2]
                if issue != "${parent_issue}" and not issue.startswith(repo + "#"):
                    raise Invalid("command outside approved repository")
                if step["argv"][1] == "autodispatch" and step["argv"][4] not in (
                    "${agent}",
                    manifest["agent"],
                ):
                    raise Invalid("command uses unapproved agent")
    if not isinstance(manifest["agent"], str) or not re.fullmatch(
        r"[A-Za-z0-9_-]+", manifest["agent"]
    ):
        raise Invalid("invalid agent")
    if not isinstance(manifest["agent_executable"], str) or not re.fullmatch(
        r"[A-Za-z0-9_-]+", manifest["agent_executable"]
    ):
        raise Invalid("invalid agent executable")
    if not isinstance(manifest["baseline_sha"], str) or not re.fullmatch(
        r"[0-9a-f]{40}", manifest["baseline_sha"]
    ):
        raise Invalid("invalid baseline SHA")
    if (
        not isinstance(manifest["base_branch"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", manifest["base_branch"])
        or ".." in manifest["base_branch"]
    ):
        raise Invalid("invalid base branch")
    paths = []
    for field in ("baseline_dir", "output_dir", "isolated_home"):
        value = manifest[field]
        if (
            not isinstance(value, str)
            or not value.startswith("/")
            or ".." in Path(value).parts
            or "${" in value
        ):
            raise Invalid("unsafe path")
        path = Path(value)
        try:
            if path.resolve() != path:
                raise Invalid("unsafe path")
        except (OSError, RuntimeError):
            raise Invalid("unsafe path") from None
        paths.append(path)
    baseline, output, home = paths
    if (
        home == Path("/")
        or not home.is_dir()
        or manifest["isolated_home"] != os.environ.get("HOME")
    ):
        raise Invalid("unsafe or mismatched isolated HOME")
    try:
        if any(
            (baseline / arg).resolve() != baseline / arg for arg in manifest["baseline_command"][1:]
        ):
            raise Invalid("unsafe path")
    except (OSError, RuntimeError):
        raise Invalid("unsafe path") from None
    executable = baseline / ".venv/bin" / manifest["baseline_command"][0]
    try:
        if (
            executable.resolve() != executable
            or (baseline / fixture).resolve() != baseline / fixture
        ):
            raise Invalid("unsafe path")
    except (OSError, RuntimeError):
        raise Invalid("unsafe path") from None
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise Invalid("baseline executable unavailable")
    if not (baseline / fixture).exists():
        raise Invalid("baseline fixture unavailable")
    if (
        output == baseline
        or baseline in output.parents
        or output in baseline.parents
        or output.exists()
    ):
        raise Invalid("unsafe output path")
    return baseline, output


def _verify_baseline_tests(baseline, git, command, expected):
    try:
        with tempfile.TemporaryDirectory() as temp:
            report = Path(temp) / "results.xml"
            env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": temp}
            subprocess.run(
                [
                    str(baseline / ".venv/bin/python"),
                    "-B",
                    "-m",
                    "pytest",
                    "-o",
                    "addopts=",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    f"--junitxml={report}",
                ],
                cwd=baseline,
                env=env,
                check=True,
                capture_output=True,
                timeout=600,
            )
            cases = ET.parse(report).iter("testcase")
            if not any(
                not any(case.find(tag) is not None for tag in ("skipped", "failure", "error"))
                for case in cases
            ):
                raise Invalid("baseline tests failed")
            try:
                result = subprocess.run(
                    [str(baseline / ".venv/bin" / command[0]), *command[1:]],
                    cwd=baseline,
                    env=env,
                    check=True,
                    capture_output=True,
                    timeout=600,
                )
            except (OSError, subprocess.SubprocessError):
                raise Invalid("baseline command failed") from None
            if expected.encode("utf-8") not in result.stdout:
                raise Invalid("baseline listing mismatch")
    except (OSError, subprocess.SubprocessError, ET.ParseError):
        raise Invalid("baseline tests failed") from None
    if git("status", "--porcelain"):
        raise Invalid("baseline changed during checks")


def _check_github(repo, expected_login):
    """Verify GitHub's reported identity and repository permissions without exposing output."""
    try:
        user = subprocess.run(
            ["gh", "api", "--method", "GET", "--include", "/user"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
        _, body = user.replace("\r\n", "\n").split("\n\n", 1)
        login = json.loads(body)["login"]
        if not isinstance(login, str) or login.lower() != expected_login.lower():
            raise Invalid("GitHub identity mismatch")
        result = subprocess.run(
            ["gh", "api", "--method", "GET", f"/repos/{repo}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        permissions = json.loads(result.stdout)["permissions"]
        if permissions.get("pull") is not True or permissions.get("push") is not True:
            raise Invalid("GitHub repository permissions insufficient")
    except Invalid:
        raise
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        raise Invalid("GitHub authentication or permissions unavailable") from None


def _validate_ci_workflows(baseline):
    workflows = baseline / ".github/workflows"
    files = list(workflows.glob("*.yml")) + list(workflows.glob("*.yaml"))
    if not files:
        raise Invalid("CI workflow unavailable")
    try:
        import yaml
    except ImportError:
        raise Invalid("CI validation requires PyYAML") from None

    try:
        for path in files:
            text = path.read_text()
            workflow = yaml.safe_load(text)
            if (
                not isinstance(workflow, dict)
                or "pull_request_target" in text
                or re.search(r"\bsecrets\b", text, re.IGNORECASE)
            ):
                raise Invalid("invalid CI workflow")
            jobs = workflow.get("jobs")
            permissions = [workflow.get("permissions")]
            if isinstance(jobs, dict):
                permissions.extend(
                    job.get("permissions") for job in jobs.values() if isinstance(job, dict)
                )
            if any(
                value == "write-all" or (isinstance(value, dict) and "write" in value.values())
                for value in permissions
            ):
                raise Invalid("invalid CI workflow")
    except (OSError, ValueError, yaml.YAMLError):
        raise Invalid("invalid CI workflow") from None


def _baseline_command(argv):
    return (
        isinstance(argv, list)
        and bool(argv)
        and isinstance(argv[0], str)
        and argv[0] != "workdash"
        and re.fullmatch(r"[A-Za-z0-9_-]+", argv[0]) is not None
        and all(
            isinstance(arg, str)
            and re.fullmatch(r"[A-Za-z0-9_.\-/]+", arg) is not None
            and not arg.startswith("/")
            and ".." not in Path(arg).parts
            for arg in argv
        )
    )


def _approved_command(argv):
    issue = r"(?:\$\{parent_issue\}|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*)"
    agent = r"(?:\$\{agent\}|[A-Za-z0-9_][A-Za-z0-9_-]*)"
    forms = (
        ("workdash", "list", "--refresh", "--json"),
        ("workdash", "ready", issue, "--json"),
        ("workdash", "autodispatch", issue, "--agent", agent),
        ("workdash", "autodispatch", issue, "--agent", agent, "--json"),
    )
    return (
        isinstance(argv, list)
        and all(isinstance(arg, str) for arg in argv)
        and any(
            len(argv) == len(form)
            and all(re.fullmatch(pattern, arg) for pattern, arg in zip(form, argv, strict=True))
            for form in forms
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
