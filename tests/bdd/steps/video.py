import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from pytest_bdd import given, then, when

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def video_state(tmp_path):
    repo = tmp_path / "demo_project"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Demo"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "demo@example.test"], check=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/demo/project.git"],
        check=True,
    )
    workflow = repo / ".github/workflows/test.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "name: tests\non: [push, pull_request]\npermissions: read-all\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: python -m pytest\n"
    )
    (repo / ".gitignore").write_text(".venv/\n")
    (repo / ".venv/bin").mkdir(parents=True)
    (repo / ".venv/bin/python").symlink_to(Path(sys.executable).resolve())
    config = Path(sys.prefix) / "pyvenv.cfg"
    if config.exists():
        shutil.copy(config, repo / ".venv/pyvenv.cfg")
        lib = Path(sys.prefix) / "lib"
    else:
        (repo / ".venv/pyvenv.cfg").write_text(
            f"home = {Path(sys.executable).parent}\ninclude-system-site-packages = true\n"
        )
        lib = Path(pytest.__file__).resolve().parents[3]
    (repo / ".venv/lib").symlink_to(lib, target_is_directory=True)
    executable = repo / ".venv/bin/treeproof"
    executable.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "assert sys.argv[1] == 'list'\n"
        "assert not {'GH_TOKEN', 'GITHUB_TOKEN', 'ANTHROPIC_API_KEY', 'OPENAI_API_KEY'} & os.environ.keys()\n"
        "print('\\n'.join(sorted(os.listdir(sys.argv[2]))))\n"
    )
    executable.chmod(0o755)
    (repo / "examples/release").mkdir(parents=True)
    (repo / "examples/release/fixture").write_text("example")
    (repo / "test_baseline.py").write_text("def test_baseline():\n    assert True\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "baseline"], check=True, capture_output=True
    )
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    recipe = json.loads((ROOT / "video/scenarios/first.json").read_text())
    recipe["tools"] = ["git"]
    recipe_path = tmp_path / "recipe.json"
    recipe_path.write_text(json.dumps(recipe))
    manifest = {
        "version": 1,
        "repo": "demo/project",
        "parent_issue": "demo/project#1",
        "expected_owner": "demo",
        "expected_login": "demo",
        "cost_ceiling": 10,
        "approval_policy": "operator approval required",
        "agent": "demo-agent",
        "agent_executable": "git",
        "baseline_dir": str(repo),
        "baseline_sha": sha,
        "baseline_command": ["treeproof", "list", "examples/release"],
        "baseline_fixture": "examples/release",
        "baseline_expected_text": "fixture",
        "base_branch": "main",
        "output_dir": str(tmp_path / "run"),
        "isolated_home": str(tmp_path / "home"),
        "safety_attestations": {
            "isolated_environment_and_credentials": True,
            "effective_endpoint_permissions": True,
            "ci_safety_and_viability": True,
            "target_dashboard_scope": True,
        },
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "git").symlink_to(shutil.which("git"))
    capture_marker = tmp_path / "capture-invocations"
    for tool in ("workdash", "zellij", "asciinema", "ffmpeg"):
        executable = bindir / tool
        executable.write_text(
            f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
            f"if sys.argv[1:] != ['--version']: Path({str(capture_marker)!r}).open('a').write({tool!r} + '\\n')\n"
            "else: print('test version')\n"
        )
        executable.chmod(0o755)
    gh = bindir / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "if sys.argv[-1] == '--version': print('gh test'); sys.exit()\n"
        "if os.environ.get('VIDEO_GH_FAIL'): sys.exit(1)\n"
        "if sys.argv[-1] == '/user':\n"
        "    print('HTTP/2 200 OK\\r\\n\\r\\n' + json.dumps({'login': 'demo'}), end='')\n"
        "else: print(json.dumps({'permissions': {'pull': True, 'push': True}}))\n"
    )
    gh.chmod(0o755)
    config = tmp_path / "home/.config/workdash/config.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "github_username": "demo",
                "repositories": ["demo/project"],
                "todo_repository": "demo/project",
                "workdir": str(tmp_path),
                "open": "git",
                "analysis_viewer": {"command": "git", "format": "markdown", "needs_pane": False},
                "agents": {"demo-agent": {"launch": "git"}},
            }
        )
    )
    return {
        "tmp": tmp_path,
        "recipe": recipe_path,
        "manifest": manifest_path,
        "path": str(bindir),
        "home": str(tmp_path / "home"),
        "capture_marker": capture_marker,
    }


@given("a video recipe and an approved sandbox manifest")
def approved(video_state):
    video_state["allow"] = "demo/project"


@given("a video recipe and a sandbox missing a safety attestation")
def missing_attestation(video_state):
    approved(video_state)
    manifest = json.loads(video_state["manifest"].read_text())
    del manifest["safety_attestations"]["target_dashboard_scope"]
    video_state["manifest"].write_text(json.dumps(manifest))


@then("preflight rejects the missing safety attestation")
def rejected_attestation(video_state):
    assert video_state["result"].returncode != 0
    assert "safety attestation" in video_state["result"].stdout


@given("a video recipe and an unapproved sandbox manifest")
def unapproved(video_state):
    video_state["allow"] = "other/project"


@when("the director runs video preflight")
def run_preflight(video_state):
    video_state["result"] = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "preflight",
            str(video_state["recipe"]),
            "--sandbox",
            str(video_state["manifest"]),
            "--allow-repo",
            video_state["allow"],
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": video_state["path"],
            "HOME": video_state["home"],
            "VIDEO_GH_FAIL": video_state.get("gh_fail", ""),
        },
    )


@then("preflight passes local checks")
def accepted(video_state):
    assert video_state["result"].returncode == 0, video_state["result"].stdout
    assert "Local checks passed" in video_state["result"].stdout
    assert not video_state["capture_marker"].exists()


@then("CI workflow safety and execution and the remaining prerequisites are reported as unverified")
def unverified(video_state):
    for requirement in (
        "effective GitHub endpoint grants",
        "isolation",
        "CI workflow test execution and viability",
        "manually verify CI triggers and enabled pytest execution",
        "spending limits",
        "approval policy",
    ):
        assert requirement in video_state["result"].stdout


@then("preflight rejects the repository")
def rejected(video_state):
    assert video_state["result"].returncode != 0
    assert "repository not approved" in video_state["result"].stdout


@given("a video recipe with declarative capture actions")
def capture_actions(video_state):
    recipe = json.loads(video_state["recipe"].read_text())
    recipe["scenes"][0]["steps"].extend(
        [
            {"type": "keys", "value": "r"},
            {"type": "wait_screen", "contains": "Release integrity", "timeout": 60},
            {
                "type": "wait_evidence",
                "probe": "native_children",
                "subject": "${parent_issue}",
                "min_count": 2,
                "timeout": 60,
            },
            {"type": "focus_pane", "pane": "agent"},
            {"type": "hold", "seconds": 3},
            {"type": "operator_pause", "prompt": "Review before continuing"},
            {
                "type": "workdash_write",
                "pane": "agent",
                "message": "Add regression tests",
                "attribution": "scripted operator",
            },
        ]
    )
    video_state["recipe"].write_text(json.dumps(recipe))


@when("the director validates the video recipe")
def validate_recipe(video_state):
    video_state["result"] = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "validate",
            str(video_state["recipe"]),
            "--sandbox",
            str(video_state["manifest"]),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": video_state["path"], "HOME": video_state["home"]},
    )


@then("the recipe is accepted without starting capture")
def recipe_accepted(video_state):
    assert video_state["result"].returncode == 0, video_state["result"].stdout
    assert "Recipe accepted" in video_state["result"].stdout
    assert not video_state["capture_marker"].exists()


@given("a video recipe and a dashboard configured for broad repository access")
def broad_config(video_state):
    approved(video_state)
    path = Path(video_state["home"]) / ".config/workdash/config.json"
    config = json.loads(path.read_text())
    config["repositories"] = ["demo/*"]
    path.write_text(json.dumps(config))


@then("preflight rejects the dashboard configuration")
def rejected_config(video_state):
    assert video_state["result"].returncode != 0
    assert "configuration" in video_state["result"].stdout


@given("the baseline listing command fails")
def failing_listing(video_state):
    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    (repo / ".venv/bin/treeproof").write_text("#!/bin/sh\necho secret >&2\nexit 99\n")


@then("preflight rejects the baseline listing without exposing its output")
def rejected_listing(video_state):
    result = video_state["result"]
    assert result.returncode != 0
    assert "baseline command failed" in result.stdout
    assert "secret" not in result.stdout + result.stderr


@given("GitHub authentication cannot be verified")
def unauthenticated(video_state):
    video_state["gh_fail"] = "1"


@then("preflight rejects GitHub authentication")
def rejected_authentication(video_state):
    assert video_state["result"].returncode != 0
    assert "GitHub authentication" in video_state["result"].stdout


@then("the first-video plan includes the baseline release listing")
def baseline_listing(video_state):
    recipe = json.loads(Path(video_state["recipe"]).read_text())
    commands = [
        step["argv"]
        for scene in recipe["scenes"]
        for step in scene["steps"]
        if step["type"] == "cli"
    ]
    listing = ["treeproof", "list", "examples/release"]
    dispatches = [i for i, argv in enumerate(commands) if argv[:2] == ["workdash", "autodispatch"]]
    assert listing in commands
    assert dispatches
    assert commands.index(listing) < dispatches[0]


@given("the offline rehearsal fixture")
def rehearsal_fixture(video_state):
    video_state["recipe"] = ROOT / "video/scenarios/rehearsal.json"


@given("a video recipe with a screen wait that never succeeds")
def never_succeeds(video_state):
    recipe_path = Path(video_state["recipe"])
    if recipe_path.is_relative_to(ROOT):
        recipe_path = video_state["tmp"] / "recipe-fail.json"
        recipe_path.write_text((ROOT / "video/scenarios/rehearsal.json").read_text())
        video_state["recipe"] = recipe_path
    recipe = json.loads(recipe_path.read_text())
    recipe["scenes"][0]["steps"].append(
        {"type": "wait_screen", "contains": "NEVER-APPEARS-7f3c", "timeout": 5}
    )
    recipe_path.write_text(json.dumps(recipe))


def _run_capture(video_state, *extra):
    run_dir = Path(video_state["tmp"]) / "capture-run"
    video_state["run_dir"] = run_dir
    video_state["result"] = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "capture",
            str(video_state["recipe"]),
            "--run-dir",
            str(run_dir),
            *extra,
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": video_state["path"],
            "HOME": video_state["home"],
            "WORKDASH_HOST": "127.0.0.1:9",
        },
    )


@when("the director runs a live capture without a sandbox manifest")
def capture_live_without_sandbox(video_state):
    _run_capture(video_state, "--live")


@when("the director runs a live capture into an unapproved run directory")
def capture_unapproved_run_dir(video_state):
    approved(video_state)
    video_state["run_dir"] = Path(video_state["tmp"]) / "outside-run"
    video_state["result"] = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "capture",
            str(video_state["recipe"]),
            "--run-dir",
            str(video_state["run_dir"]),
            "--live",
            "--sandbox",
            str(video_state["manifest"]),
            "--allow-repo",
            video_state["allow"],
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": video_state["path"],
            "HOME": video_state["home"],
            "WORKDASH_HOST": "127.0.0.1:9",
        },
    )


@when("the director runs an offline rehearsal capture")
def capture_rehearsal(video_state):
    if not os.environ.get("WORKDASH_TEST_SITE_CAPTURES"):
        pytest.skip(
            "Set WORKDASH_TEST_SITE_CAPTURES=1 with pinned Zellij and uv to run the rehearsal capture"
        )
    assert shutil.which("zellij") and shutil.which("uv")
    run_dir = Path(video_state["tmp"]) / "capture-run"
    video_state["run_dir"] = run_dir
    env = os.environ.copy()
    env.pop("WORKDASH_HOST", None)
    video_state["result"] = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "capture",
            str(video_state["recipe"]),
            "--run-dir",
            str(run_dir),
            "--rehearsal",
        ],
        capture_output=True,
        text=True,
        env=env,
    )


@then("capture rejects the run before starting a session")
def rejected_before_session(video_state):
    assert video_state["result"].returncode != 0
    assert "live capture requires --sandbox" in video_state["result"].stdout
    assert not video_state["run_dir"].exists()


@then("capture rejects the run directory before starting a session")
def rejected_run_dir(video_state):
    assert video_state["result"].returncode != 0
    assert "outside the approved output directory" in video_state["result"].stdout
    assert not video_state["run_dir"].exists()


@then("the run keeps a labelled recording and a timestamped evidence journal")
def labelled_recording(video_state):
    run_dir = video_state["run_dir"]
    cast_lines = (run_dir / "raw/session-01.cast").read_text().splitlines()
    header = json.loads(cast_lines[0])
    assert "TEST/REHEARSAL" in header["title"]
    assert any("TEST/REHEARSAL" in json.loads(line)[2] for line in cast_lines[1:])
    timeline = [
        json.loads(line) for line in (run_dir / "raw/timeline.jsonl").read_text().splitlines()
    ]
    assert timeline[0]["kind"] == "start" and "t" in timeline[0] and "utc" in timeline[0]
    assert timeline[-1]["kind"] == "capture_end"
    evidence = [
        json.loads(line) for line in (run_dir / "raw/evidence.jsonl").read_text().splitlines()
    ]
    assert any(event["kind"] == "marker" for event in evidence)
    assert any(event["kind"] == "cli_output" for event in evidence)


@then("the run manifest marks the rehearsal mode so it cannot pass as a live recording")
def rehearsal_manifest(video_state):
    manifest = json.loads((video_state["run_dir"] / "manifest.json").read_text())
    assert manifest["mode"] == "rehearsal"
    assert manifest["status"] == "captured"
    assert "TEST/REHEARSAL" in manifest["label"]


@then("the run exits nonzero and preserves a valid partial recording")
def partial_recording(video_state):
    assert video_state["result"].returncode != 0
    cast_lines = (video_state["run_dir"] / "raw/session-01.cast").read_text().splitlines()
    assert json.loads(cast_lines[0])["version"] == 2
    assert len(cast_lines) > 1


@then("the timeline records the timeout and the run manifest is partial")
def partial_timeline(video_state):
    timeline = [
        json.loads(line)
        for line in (video_state["run_dir"] / "raw/timeline.jsonl").read_text().splitlines()
    ]
    assert any(event["kind"] == "timeout" for event in timeline)
    manifest = json.loads((video_state["run_dir"] / "manifest.json").read_text())
    assert manifest["status"] == "partial"
