import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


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
            "isolated_environment_and_account": True,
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


def run_preflight(video_state):
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "preflight",
            str(video_state["recipe"]),
            "--sandbox",
            str(video_state["manifest"]),
            "--allow-repo",
            "demo/project",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": video_state["path"], "HOME": video_state["home"]},
    )


@pytest.mark.parametrize(
    "attestation",
    [
        "isolated_environment_and_account",
        "effective_endpoint_permissions",
        "ci_safety_and_viability",
        "target_dashboard_scope",
    ],
)
@pytest.mark.parametrize("value", [None, False])
def test_preflight_requires_safety_attestations(video_state, attestation, value):
    manifest = json.loads(video_state["manifest"].read_text())
    if value is None:
        del manifest["safety_attestations"][attestation]
    else:
        manifest["safety_attestations"][attestation] = value
    video_state["manifest"].write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "safety attestation" in result.stdout


def test_preflight_rejects_missing_attestations(video_state):
    manifest = json.loads(video_state["manifest"].read_text())
    del manifest["safety_attestations"]
    video_state["manifest"].write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "safety attestation" in result.stdout


def commit_baseline(video_state, repo, message, stage="-A"):
    subprocess.run(["git", "-C", str(repo), "add", stage], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", message], check=True, capture_output=True
    )
    manifest = json.loads(video_state["manifest"].read_text())
    manifest["baseline_sha"] = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    video_state["manifest"].write_text(json.dumps(manifest))


@pytest.mark.parametrize("home", [None, "other", "relative", "parent", "symlink", "root"])
def test_preflight_rejects_undeclared_or_unsafe_home(video_state, tmp_path, home):
    manifest = json.loads(video_state["manifest"].read_text())
    if home is None:
        del manifest["isolated_home"]
    else:
        link = tmp_path / "home-link"
        link.symlink_to(video_state["home"], target_is_directory=True)
        manifest["isolated_home"] = {
            "other": str(tmp_path / "other"),
            "relative": "home",
            "parent": str(tmp_path / "home/../home"),
            "symlink": str(link),
            "root": "/",
        }[home]
    video_state["manifest"].write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode != 0


def test_preflight_accepts_isolated_account_without_repository_restricted_credential(video_state):
    result = run_preflight(video_state)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "credential access may extend beyond the approved repository" in result.stdout


def test_preflight_reports_home_attestation_not_proof(video_state):
    result = run_preflight(video_state)
    assert "director declarations, not independently verified" in result.stdout
    assert result.returncode == 0, result.stdout + result.stderr
    assert "director attestation" in result.stdout
    assert "isolation" in result.stdout


def test_preflight_reports_first_video_baseline_as_unverified(video_state):
    result = run_preflight(video_state)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not video_state["capture_marker"].exists()
    for requirement in (
        "effective GitHub endpoint grants",
        "isolation",
        "CI workflow test execution and viability",
        "manually verify CI triggers and enabled pytest execution",
        "approval policy",
    ):
        assert requirement in result.stdout
    assert "Baseline listing semantics and fixture contents are unverified" in result.stdout
    assert "director must verify the baseline" in result.stdout
    assert "before capture" in result.stdout


def test_preflight_does_not_verify_target_dashboard(video_state, monkeypatch):
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:18765")
    result = run_preflight(video_state)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "target dashboard identity and repository scope" in result.stdout
    assert "director must verify" in result.stdout
    assert "Not authorization for capture" in result.stdout


@pytest.mark.parametrize("username, succeeds", [("DEMO", True), ("other-user", False)])
def test_preflight_checks_configured_github_identity(video_state, username, succeeds):
    from pathlib import Path

    path = Path(video_state["home"]) / ".config/workdash/config.json"
    config = json.loads(path.read_text())
    config["github_username"] = username
    path.write_text(json.dumps(config))

    result = run_preflight(video_state)
    assert (result.returncode == 0) == succeeds, result.stdout + result.stderr
    if not succeeds:
        assert "configuration" in result.stdout


def test_preflight_keeps_credentials_out_of_baseline(video_state, monkeypatch):
    from pathlib import Path

    for name in ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, "test-credential")
    gh = Path(video_state["path"]) / "gh"
    script = gh.read_text().replace(
        "if os.environ.get('VIDEO_GH_FAIL')",
        "if not os.environ.get('GH_TOKEN'): sys.exit(1)\nif os.environ.get('VIDEO_GH_FAIL')",
    )
    gh.write_text(script)
    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    (repo / "test_baseline.py").write_text(
        "import os\ndef test_baseline():\n"
        "    assert not {'GH_TOKEN', 'GITHUB_TOKEN', 'ANTHROPIC_API_KEY', "
        "'OPENAI_API_KEY'} & os.environ.keys()\n"
    )
    commit_baseline(video_state, repo, "check baseline environment")
    result = run_preflight(video_state)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "isolation" in result.stdout


def test_preflight_rejects_baseline_outside_configured_checkout(video_state, tmp_path):
    from pathlib import Path

    path = Path(video_state["home"]) / ".config/workdash/config.json"
    config = json.loads(path.read_text())
    config["workdir"] = str(tmp_path / "other")
    path.write_text(json.dumps(config))

    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "baseline does not match configured checkout" in result.stdout


def test_preflight_without_pythonpath(video_state, tmp_path):
    import site
    from pathlib import Path

    env_dir = tmp_path / "director-env"
    subprocess.run([sys.executable, "-m", "venv", str(env_dir)], check=True)
    python = env_dir / "bin/python"
    site_dir = Path(
        subprocess.check_output(
            [str(python), "-c", "import site; print(site.getsitepackages()[0])"], text=True
        ).strip()
    )
    for entry in Path(site.getsitepackages()[0]).iterdir():
        if "workdash" not in entry.name.lower() and not (site_dir / entry.name).exists():
            (site_dir / entry.name).symlink_to(entry)
    env = {**os.environ, "PATH": video_state["path"], "HOME": video_state["home"]}
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [
            str(python),
            str(ROOT / "video/generate.py"),
            "preflight",
            str(video_state["recipe"]),
            "--sandbox",
            str(video_state["manifest"]),
            "--allow-repo",
            "demo/project",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Local checks passed" in result.stdout

    result = subprocess.run(
        [
            str(python),
            "-S",
            str(ROOT / "video/generate.py"),
            "preflight",
            str(video_state["recipe"]),
            "--sandbox",
            str(video_state["manifest"]),
            "--allow-repo",
            "demo/project",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode != 0
    assert "Workdash dependencies unavailable" in result.stdout
    assert "Traceback" not in result.stderr


def test_recipe_accepts_director_readable_checkpoint(video_state):
    path = video_state["recipe"]
    recipe = json.loads(path.read_text())
    recipe["scenes"][0]["steps"][2]["requirements"] = [
        {"id": "different_evidence", "condition": "Show the widget is ready."}
    ]
    path.write_text(json.dumps(recipe))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "validate",
            str(path),
            "--sandbox",
            str(video_state["manifest"]),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: r.update(version=2), "unsupported recipe version"),
        (
            lambda r: r["scenes"][0]["steps"][2]["requirements"].__setitem__(
                0,
                {
                    "id": "evidence",
                    "facts": [{"subject": "widget", "predicate": "is", "expected": "ready"}],
                },
            ),
            "invalid requirement fields",
        ),
        (
            lambda r: r["scenes"][0]["steps"][2].update(
                requirements=[{"id": "evidence", "condition": "  "}]
            ),
            "invalid requirement condition",
        ),
        (
            lambda r: r["scenes"][0]["steps"][2].update(facts=["root_issue"]),
            "invalid checkpoint fields",
        ),
        (
            lambda r: r["scenes"][0]["steps"][2].update(
                requirements=[{"id": "unsafe; secret", "condition": "A condition."}]
            ),
            "invalid requirement id",
        ),
        (
            lambda r: r["scenes"][1]["steps"][0].update(argv=["sh", "-c", "echo secret"]),
            "unapproved command",
        ),
        (
            lambda r: r["scenes"][1]["steps"][0].update(
                argv=["workdash", "autodispatch", "${unknown}", "--agent", "${agent}"]
            ),
            "unresolved variable",
        ),
        (lambda r: r["terminal"].update(cols=0), "invalid terminal"),
    ],
)
def test_recipe_rejects_unsafe_configuration(video_state, change, message):
    path = video_state["recipe"]
    recipe = json.loads(path.read_text())
    change(recipe)
    path.write_text(json.dumps(recipe))
    result = subprocess.run(
        [sys.executable, str(ROOT / "video/generate.py"), "validate", str(path)],
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert message in result.stdout
    assert "secret" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("output_dir", "/tmp/../secret", "unsafe path"),
        ("parent_issue", "other/project#1", "invalid parent issue"),
        ("baseline_sha", "0" * 40, "baseline does not match manifest"),
        ("agent_executable", "definitely-missing-agent", "required tool unavailable"),
        ("repo", "demo/*", "repository not approved"),
        ("expected_owner", "other", "invalid expected owner"),
        ("expected_login", "", "invalid expected login"),
        ("approval_policy", "", "invalid approval policy"),
    ],
)
def test_preflight_rejects_invalid_manifest(video_state, field, value, message):
    path = video_state["manifest"]
    manifest = json.loads(path.read_text())
    manifest[field] = value
    path.write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert message in result.stdout
    assert "readiness unverified" not in result.stdout
    assert "secret" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "argv",
    [
        ["workdash", "list", "--refresh", "--json"],
        ["treeproof", "list", "examples/release"],
        ["workdash", "ready", "demo/project#42", "--json"],
        ["workdash", "autodispatch", "demo/project#42", "--agent", "codex"],
    ],
)
def test_recipe_accepts_approved_commands(video_state, argv):
    path = video_state["recipe"]
    recipe = json.loads(path.read_text())
    recipe["scenes"][1]["steps"][0]["argv"] = argv
    path.write_text(json.dumps(recipe))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "validate",
            str(path),
            "--sandbox",
            str(video_state["manifest"]),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    "argv",
    [
        ["treeproof", "list", "../release"],
        ["treeproof", "list", "/tmp/release"],
        ["treeproof", "list", "${unknown}"],
        ["workdash", "ready", "${unknown}", "--json"],
        ["workdash", "ready", "demo/project#42;echo secret", "--json"],
        ["workdash", "autodispatch", "demo/project#42", "--agent", "--help"],
        ["workdash", "list", "--json", "--refresh", "--host", "evil"],
    ],
)
def test_recipe_rejects_unapproved_arguments(video_state, argv):
    path = video_state["recipe"]
    recipe = json.loads(path.read_text())
    recipe["scenes"][1]["steps"][0]["argv"] = argv
    path.write_text(json.dumps(recipe))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "validate",
            str(path),
            "--sandbox",
            str(video_state["manifest"]),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert "unapproved command or unresolved variable" in result.stdout
    assert "secret" not in result.stdout + result.stderr


def test_preflight_rejects_command_outside_sandbox_repo(video_state):
    path = video_state["recipe"]
    recipe = json.loads(path.read_text())
    recipe["scenes"][1]["steps"][0]["argv"] = ["workdash", "ready", "other/project#42", "--json"]
    path.write_text(json.dumps(recipe))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "command outside approved repository" in result.stdout
    assert "readiness unverified" not in result.stdout


def test_preflight_rejects_unapproved_command_agent(video_state):
    path = video_state["recipe"]
    recipe = json.loads(path.read_text())
    recipe["scenes"][1]["steps"][0]["argv"][-1] = "codex"
    path.write_text(json.dumps(recipe))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "command uses unapproved agent" in result.stdout
    assert "readiness unverified" not in result.stdout


@pytest.mark.parametrize("tool", ["git", "gh", "zellij", "workdash"])
@pytest.mark.parametrize("failure", ["missing", "version"])
def test_preflight_requires_capture_tools_even_when_not_declared(video_state, tool, failure):
    path = Path(video_state["path"]) / tool
    path.unlink()
    if failure == "version":
        path.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(1)\n")
        path.chmod(0o755)
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert (
        "required tool unavailable" if failure == "missing" else "tool version unavailable"
    ) in result.stdout


def test_preflight_rejects_missing_ci_configuration(video_state):
    from pathlib import Path

    manifest = json.loads(video_state["manifest"].read_text())
    workflow = Path(manifest["baseline_dir"]) / ".github/workflows/test.yml"
    workflow.unlink()
    commit_baseline(video_state, manifest["baseline_dir"], "remove CI")
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "CI workflow" in result.stdout


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("baseline", "baseline tests failed"),
        ("workflow", "invalid CI workflow"),
        ("agent", "agent launch executable mismatch"),
    ],
)
def test_preflight_checks_local_requirements(video_state, change, message):
    from pathlib import Path

    manifest = json.loads(video_state["manifest"].read_text())
    repo = Path(manifest["baseline_dir"])
    if change == "agent":
        config = Path(video_state["home"]) / ".config/workdash/config.json"
        data = json.loads(config.read_text())
        data["agents"]["demo-agent"]["launch"] = "workdash"
        config.write_text(json.dumps(data))
    else:
        if change == "baseline":
            (repo / "test_baseline.py").write_text("def test_baseline():\n    assert False\n")
        else:
            (repo / ".github/workflows/test.yml").write_text(
                "on: pull_request_target\npermissions: read-all\njobs: {}\n"
            )
        commit_baseline(video_state, repo, "change")
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert message in result.stdout


@pytest.mark.parametrize(
    "reference", ["secrets.TOKEN", "secrets['TOKEN']", 'secrets["TOKEN"]', "toJSON(secrets)"]
)
def test_preflight_rejects_secret_context(video_state, reference):
    from pathlib import Path

    manifest = json.loads(video_state["manifest"].read_text())
    repo = Path(manifest["baseline_dir"])
    workflow = repo / ".github/workflows/test.yml"
    workflow.write_text(workflow.read_text() + "      - run: echo ${{ " + reference + " }}\n")
    commit_baseline(video_state, repo, "workflow")
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "invalid CI workflow" in result.stdout
    assert "TOKEN" not in result.stdout + result.stderr


def test_preflight_uses_baseline_environment_for_src_layout(video_state):
    from pathlib import Path

    manifest = json.loads(video_state["manifest"].read_text())
    repo = Path(manifest["baseline_dir"])
    (repo / ".venv/pyvenv.cfg").unlink()
    (repo / ".venv/lib").unlink()
    (repo / ".venv/bin/python").unlink()
    subprocess.run(
        [sys.executable, "-m", "venv", "--system-site-packages", str(repo / ".venv")], check=True
    )
    package = repo / "src/treeproof_example"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 42\n")
    (repo / "test_baseline.py").write_text(
        "import sys\nfrom treeproof_example import VALUE\n"
        f"def test_baseline():\n    assert VALUE == 42\n    assert sys.prefix != {sys.prefix!r}\n"
    )
    site = subprocess.check_output(
        [str(repo / ".venv/bin/python"), "-c", "import site; print(site.getsitepackages()[0])"],
        text=True,
    ).strip()
    (Path(site) / "treeproof.pth").write_text(
        str(repo / "src") + "\n" + next(p for p in sys.path if p.endswith("site-packages")) + "\n"
    )
    commit_baseline(video_state, repo, "src layout")
    result = run_preflight(video_state)
    assert result.returncode == 0, result.stdout + result.stderr


def test_recipe_rejects_placeholder_in_condition(video_state):
    path = video_state["recipe"]
    recipe = json.loads(path.read_text())
    recipe["scenes"][0]["steps"][2]["requirements"][0]["condition"] = "Show ${unknown}."
    path.write_text(json.dumps(recipe))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "validate",
            str(path),
            "--sandbox",
            str(video_state["manifest"]),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert "invalid requirement condition" in result.stdout
    assert "unknown" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "workflow",
    [
        "on: workflow_dispatch\npermissions: read-all\njobs: {}\n",
        "on: [push, pull_request]\npermissions: read-all\njobs:\n  test:\n"
        "    if: false\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hello\n",
    ],
)
def test_preflight_reports_ci_execution_as_unverified(video_state, workflow):
    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    (repo / ".github/workflows/test.yml").write_text(workflow)
    commit_baseline(video_state, repo, "change")
    result = run_preflight(video_state)
    assert result.returncode == 0, result.stdout
    assert "Unverified:" in result.stdout
    assert "CI workflow test execution and viability" in result.stdout


@pytest.mark.parametrize("key", ["on", "'on'"])
def test_preflight_accepts_mapping_ci_triggers(video_state, key):
    from pathlib import Path

    manifest = json.loads(video_state["manifest"].read_text())
    repo = Path(manifest["baseline_dir"])
    workflow = repo / ".github/workflows/test.yml"
    workflow.write_text(
        workflow.read_text().replace(
            "on: [push, pull_request]", f"{key}: {{push: null, pull_request: {{}}}}"
        )
    )
    commit_baseline(video_state, repo, "change")
    result = run_preflight(video_state)
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    "step",
    [
        {"type": "keys", "value": "${secret}"},
        {"type": "wait_screen", "contains": "", "timeout": 60},
        {
            "type": "wait_evidence",
            "probe": "native_children",
            "subject": "${unknown}",
            "min_count": 2,
            "timeout": 60,
        },
        {"type": "focus_pane", "pane": "${unknown}"},
        {"type": "focus_pane", "pane": "dashboard", "pane_title": "code_demo"},
        {"type": "focus_pane", "pane": "agent", "pane_title": "shell"},
        {"type": "wait_screen", "contains": "text", "timeout": 0},
    ],
)
def test_recipe_rejects_invalid_capture_actions(video_state, step):
    recipe = json.loads(video_state["recipe"].read_text())
    recipe["scenes"][0]["steps"].append(step)
    video_state["recipe"].write_text(json.dumps(recipe))
    result = subprocess.run(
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
    )
    assert result.returncode != 0
    assert {
        "keys": "invalid keys",
        "wait_screen": "invalid screen wait",
        "wait_evidence": "invalid evidence wait",
        "focus_pane": "invalid pane focus",
    }[step["type"]] in result.stdout
    assert "secret" not in result.stdout + result.stderr


def test_recipe_accepts_targeted_agent_actions(video_state):
    recipe = json.loads(video_state["recipe"].read_text())
    recipe["scenes"][0]["steps"].extend(
        [
            {"type": "focus_pane", "pane": "agent", "pane_title": "code_demo"},
            {
                "type": "workdash_write",
                "pane": "agent",
                "pane_title": "code_demo",
                "message": "hello",
                "attribution": "human",
            },
        ]
    )
    video_state["recipe"].write_text(json.dumps(recipe))
    result = subprocess.run(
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
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("dirty", [False, True])
def test_preflight_leaves_baseline_clean_and_rejects_test_changes(video_state, dirty):
    from pathlib import Path

    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    if dirty:
        (repo / "test_baseline.py").write_text(
            "from pathlib import Path\ndef test_baseline():\n    Path('created.txt').write_text('changed')\n"
        )
        commit_baseline(video_state, repo, "dirty test", stage="test_baseline.py")
    for _ in range(1 if dirty else 2):
        result = run_preflight(video_state)
        if dirty:
            assert result.returncode != 0
            assert "baseline" in result.stdout
        else:
            assert result.returncode == 0, result.stdout + result.stderr
            assert not subprocess.check_output(
                ["git", "-C", str(repo), "status", "--porcelain"], text=True
            )


@pytest.mark.parametrize(
    "field,value",
    [
        ("repositories", ["demo/*"]),
        ("repositories", ["demo/project", "other/project"]),
        ("todo_repository", "other/project"),
        ("listens", ["192.168.1.1@192.168.1.2"]),
        ("open_needs_pane", "invalid"),
    ],
)
def test_preflight_rejects_unsafe_dashboard_config(video_state, field, value):
    from pathlib import Path

    path = Path(video_state["home"]) / ".config/workdash/config.json"
    config = json.loads(path.read_text())
    config[field] = value
    path.write_text(json.dumps(config))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "configuration" in result.stdout


def test_preflight_runs_failing_baseline_despite_configured_collect_only(video_state):
    from pathlib import Path

    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    (repo / "pytest.ini").write_text("[pytest]\naddopts = --collect-only\n")
    (repo / "test_baseline.py").write_text("def test_baseline():\n    assert False\n")
    commit_baseline(video_state, repo, "failing test")
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "baseline tests failed" in result.stdout


def test_preflight_runs_failing_baseline_despite_inherited_pytest_options(video_state):
    from pathlib import Path

    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    (repo / "test_baseline.py").write_text("def test_baseline():\n    assert False\n")
    commit_baseline(video_state, repo, "failing test", stage=".")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "preflight",
            str(video_state["recipe"]),
            "--sandbox",
            str(video_state["manifest"]),
            "--allow-repo",
            "demo/project",
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": video_state["path"],
            "HOME": video_state["home"],
            "PYTEST_ADDOPTS": "--collect-only",
        },
    )
    assert result.returncode != 0
    assert "baseline tests failed" in result.stdout


def test_preflight_ignores_inherited_python_module_overrides(video_state, tmp_path, monkeypatch):
    from pathlib import Path

    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    (repo / "test_baseline.py").write_text("def test_baseline():\n    assert False\n")
    commit_baseline(video_state, repo, "failing test")
    fake_modules = tmp_path / "fake_modules"
    fake_modules.mkdir()
    (fake_modules / "pytest.py").write_text("raise SystemExit(0)\n")
    monkeypatch.setenv("PYTHONPATH", str(fake_modules))
    monkeypatch.setenv("PYTHONHOME", sys.base_prefix)
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "baseline tests failed" in result.stdout


@pytest.mark.parametrize(
    "step",
    [
        {"type": "hold", "seconds": 0},
        {"type": "operator_pause", "prompt": ""},
        {"type": "workdash_write", "pane": "shell", "message": "hi", "attribution": "human"},
        {"type": "workdash_write", "pane": "agent", "message": "${secret}", "attribution": "human"},
        {"type": "workdash_write", "pane": "agent", "message": "hi", "attribution": ""},
    ],
)
def test_recipe_rejects_invalid_director_actions(video_state, step):
    path = video_state["recipe"]
    recipe = json.loads(path.read_text())
    recipe["scenes"][0]["steps"].append(step)
    path.write_text(json.dumps(recipe))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "validate",
            str(path),
            "--sandbox",
            str(video_state["manifest"]),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert {
        "hold": "invalid hold",
        "operator_pause": "invalid operator pause",
        "workdash_write": "invalid attributed write",
    }[step["type"]] in result.stdout
    assert "secret" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("permissions", "valid"),
    [
        ("contents: read\n  actions: none", True),
        ("contents: write", False),
    ],
)
@pytest.mark.parametrize("job_level", [False, True])
def test_workflow_permission_mapping(video_state, permissions, valid, job_level):
    from pathlib import Path

    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    workflow = repo / ".github/workflows/test.yml"
    top = "read-all" if job_level else "\n  " + permissions
    job = (
        "    permissions:\n      " + permissions.replace("\n  ", "\n      ") + "\n"
        if job_level
        else ""
    )
    workflow.write_text(
        "on: [push, pull_request]\npermissions: "
        + top
        + "\njobs:\n  test:\n"
        + job
        + "    runs-on: ubuntu-latest\n    steps:\n      - run: pytest\n"
    )
    commit_baseline(video_state, repo, "change workflow permissions")
    result = run_preflight(video_state)
    assert (result.returncode == 0) == valid, result.stdout + result.stderr
    assert ("Local checks passed" if valid else "invalid CI workflow") in result.stdout


@pytest.mark.parametrize("field", ["expected_owner", "expected_login", "approval_policy"])
def test_preflight_requires_sandbox_declarations(video_state, field):
    path = video_state["manifest"]
    manifest = json.loads(path.read_text())
    del manifest[field]
    path.write_text(json.dumps(manifest))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "preflight",
            str(video_state["recipe"]),
            "--sandbox",
            str(path),
            "--allow-repo",
            "demo/project",
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert "invalid manifest fields" in result.stdout


def test_preflight_loads_installed_baseline_pytest_plugin(video_state, monkeypatch):
    from pathlib import Path

    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    (repo / ".venv/pyvenv.cfg").unlink()
    (repo / ".venv/lib").unlink()
    (repo / ".venv/bin/python").unlink()
    subprocess.run(
        [sys.executable, "-m", "venv", "--system-site-packages", str(repo / ".venv")], check=True
    )
    site = Path(
        subprocess.check_output(
            [str(repo / ".venv/bin/python"), "-c", "import site; print(site.getsitepackages()[0])"],
            text=True,
        ).strip()
    )
    (site / "test_dependencies.pth").write_text(
        next(p for p in sys.path if p.endswith("site-packages")) + "\n"
    )
    (site / "demo_pytest_plugin.py").write_text(
        "import pytest\n@pytest.fixture\ndef plugin_value():\n    return 42\n"
    )
    metadata = site / "demo_pytest_plugin-1.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: demo-pytest-plugin\nVersion: 1.0\n")
    (metadata / "entry_points.txt").write_text("[pytest11]\ndemo_plugin = demo_pytest_plugin\n")
    (repo / "test_baseline.py").write_text(
        "import os\ndef test_baseline(plugin_value):\n"
        "    assert plugin_value == 42\n    assert 'PYTHONHOME' not in os.environ\n"
    )
    commit_baseline(video_state, repo, "plugin baseline")
    monkeypatch.setenv("PYTHONHOME", sys.base_prefix)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    result = run_preflight(video_state)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("field", ["approval_policy", "baseline_dir", "output_dir"])
def test_preflight_rejects_unresolved_manifest_variables(video_state, field):
    path = video_state["manifest"]
    manifest = json.loads(path.read_text())
    manifest[field] += "${secret}"
    path.write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "secret" not in result.stdout + result.stderr


@pytest.mark.parametrize("field", ["baseline_dir", "output_dir"])
def test_preflight_sanitizes_path_resolution_failure(video_state, monkeypatch, capsys, field):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("video_generate", ROOT / "video/generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest_path = video_state["manifest"]
    manifest = json.loads(manifest_path.read_text())
    manifest[field] = "/tmp/secret-loop"
    manifest_path.write_text(json.dumps(manifest))
    original_resolve = Path.resolve

    def resolve(path, *args, **kwargs):
        if str(path) == "/tmp/secret-loop":
            raise RuntimeError("Symlink loop from '/tmp/secret-loop'")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "generate.py",
            "preflight",
            str(video_state["recipe"]),
            "--sandbox",
            str(manifest_path),
            "--allow-repo",
            "demo/project",
        ],
    )
    assert module.main() == 1
    output = capsys.readouterr()
    assert output.out == "Validation failed: unsafe path.\n"
    assert not output.err


@pytest.mark.parametrize("skipped", [True, False])
def test_preflight_requires_a_passing_baseline_test(video_state, skipped):
    from pathlib import Path

    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    (repo / "test_baseline.py").write_text(
        "import pytest\n@pytest.mark.skip\ndef test_baseline():\n    pass\n"
        if skipped
        else "def test_baseline():\n    assert True\n"
    )
    if skipped:
        commit_baseline(video_state, repo, "skipped test")
    result = run_preflight(video_state)
    assert (result.returncode != 0) == skipped, result.stdout + result.stderr
    if skipped:
        assert "baseline tests failed" in result.stdout


def test_preflight_rejects_failing_baseline_command_without_exposing_output(video_state):
    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    (repo / ".venv/bin/treeproof").write_text("#!/bin/sh\necho secret >&2\nexit 1\n")
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "baseline command failed" in result.stdout
    assert "secret" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("user", "scopes", "permissions", "fails"),
    [
        ("demo", "repo", {"pull": True, "push": True}, False),
        ("other", "repo", {"pull": True, "push": True}, True),
        ("demo", "", {"pull": True, "push": True}, False),
        ("demo", "", {"pull": True, "push": False}, True),
        ("demo", "", {}, True),
        ("demo", "repo", {"pull": True, "push": False}, True),
    ],
)
def test_github_preflight(video_state, user, scopes, permissions, fails):
    from pathlib import Path

    gh = Path(video_state["path"]) / "gh"
    response = (
        "HTTP/2 200 OK\r\nX-OAuth-Scopes: " + scopes + "\r\n\r\n" + json.dumps({"login": user})
    )
    gh.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"user = {response!r}\n"
        f"repo = {json.dumps({'permissions': permissions})!r}\n"
        "print(user if sys.argv[-1] == '/user' else repo)\n"
    )
    result = run_preflight(video_state)
    assert (result.returncode != 0) == fails, result.stdout + result.stderr
    if fails:
        expected = (
            "GitHub identity mismatch"
            if user != "demo"
            else "GitHub repository permissions insufficient"
        )
        assert expected in result.stdout
    else:
        assert "Local checks passed" in result.stdout


def test_github_preflight_sanitizes_gh_failure(video_state):
    from pathlib import Path

    gh = Path(video_state["path"]) / "gh"
    gh.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "if sys.argv[-1] == '--version': print('gh test'); sys.exit()\n"
        "print('secret', file=sys.stderr)\nsys.exit(1)\n"
    )
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "GitHub authentication or permissions unavailable" in result.stdout
    assert "secret" not in result.stdout + result.stderr


def test_preflight_requires_manifest_approval_for_baseline_command(video_state):
    recipe_path = video_state["recipe"]
    recipe = json.loads(recipe_path.read_text())
    recipe["scenes"][0]["steps"][3]["argv"] = ["other-tool", "inspect", "fixtures/sample"]
    recipe_path.write_text(json.dumps(recipe))
    manifest_path = video_state["manifest"]
    manifest = json.loads(manifest_path.read_text())
    manifest["baseline_command"] = ["other-tool", "inspect", "fixtures/sample"]
    manifest["baseline_fixture"] = "fixtures/sample"
    manifest["baseline_expected_text"] = "data"
    repo = Path(manifest["baseline_dir"])
    (repo / "fixtures/sample").mkdir(parents=True)
    (repo / "fixtures/sample/data").write_text("example")
    (repo / ".venv/bin/other-tool").write_text(
        f"#!{sys.executable}\nimport os, sys\nprint(os.listdir(sys.argv[2]))\n"
    )
    (repo / ".venv/bin/other-tool").chmod(0o755)
    commit_baseline(video_state, repo, "add fixture")
    manifest["baseline_sha"] = json.loads(manifest_path.read_text())["baseline_sha"]
    manifest_path.write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode == 0, result.stdout + result.stderr
    manifest["baseline_command"][-1] = "fixtures/other"
    manifest["baseline_fixture"] = "fixtures/other"
    manifest_path.write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "unapproved command" in result.stdout


@pytest.mark.parametrize(
    "argv",
    [
        ["tool", "../secret"],
        ["tool", "/tmp/file"],
        ["tool", "${unknown}"],
        ["tool", "ok;echo"],
        ["workdash", "list"],
        [],
    ],
)
def test_preflight_rejects_unsafe_baseline_approval(video_state, argv):
    path = video_state["manifest"]
    manifest = json.loads(path.read_text())
    manifest["baseline_command"] = argv
    path.write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "invalid baseline command" in result.stdout
    assert "secret" not in result.stdout + result.stderr


def test_preflight_rejects_baseline_command_through_symlink(video_state, tmp_path):
    manifest_path = video_state["manifest"]
    manifest = json.loads(manifest_path.read_text())
    (Path(manifest["baseline_dir"]) / "link").symlink_to(tmp_path, target_is_directory=True)
    manifest["baseline_command"] = ["tool", "link/file"]
    manifest["baseline_fixture"] = "link/file"
    manifest_path.write_text(json.dumps(manifest))
    recipe_path = video_state["recipe"]
    recipe = json.loads(recipe_path.read_text())
    recipe["scenes"][0]["steps"][3]["argv"] = manifest["baseline_command"]
    recipe_path.write_text(json.dumps(recipe))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "unsafe path" in result.stdout


def test_validate_requires_explicit_baseline_approval(video_state):
    recipe_path = video_state["recipe"]
    recipe = json.loads(recipe_path.read_text())
    recipe["scenes"][0]["steps"][3]["argv"] = ["rm", "-rf", "important"]
    recipe_path.write_text(json.dumps(recipe))
    command = [sys.executable, str(ROOT / "video/generate.py"), "validate", str(recipe_path)]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode != 0
    result = subprocess.run(
        command + ["--sandbox", str(video_state["manifest"])], capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "unapproved command" in result.stdout


def test_validate_accepts_exact_manifest_approval_without_running_command(video_state, tmp_path):
    recipe_path = video_state["recipe"]
    recipe = json.loads(recipe_path.read_text())
    argv = ["custom-tool", "inspect", "fixtures/sample"]
    recipe["scenes"][0]["steps"][3]["argv"] = argv
    recipe_path.write_text(json.dumps(recipe))
    manifest_path = video_state["manifest"]
    manifest = json.loads(manifest_path.read_text())
    manifest["baseline_command"] = argv
    manifest_path.write_text(json.dumps(manifest))
    executable = Path(manifest["baseline_dir"]) / ".venv/bin/custom-tool"
    marker = tmp_path / "executed"
    executable.write_text(f"#!/bin/sh\ntouch {marker}\n")
    executable.chmod(0o755)
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "validate",
            str(recipe_path),
            "--sandbox",
            str(manifest_path),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": video_state["path"]},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists()
    assert not video_state["capture_marker"].exists()


@pytest.mark.parametrize("missing", ["executable", "fixture", "escape"])
def test_preflight_checks_baseline_requirements(video_state, missing):
    manifest_path = video_state["manifest"]
    manifest = json.loads(manifest_path.read_text())
    repo = Path(manifest["baseline_dir"])
    if missing == "executable":
        (repo / ".venv/bin/treeproof").unlink()
    elif missing == "fixture":
        manifest["baseline_command"][-1] = "examples/missing"
        manifest["baseline_fixture"] = "examples/missing"
        recipe = json.loads(video_state["recipe"].read_text())
        recipe["scenes"][0]["steps"][3]["argv"] = manifest["baseline_command"]
        video_state["recipe"].write_text(json.dumps(recipe))
    else:
        manifest["baseline_fixture"] = "../outside"
    manifest_path.write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "baseline" in result.stdout or "unsafe path" in result.stdout


def test_preflight_rejects_executable_symlink_escape(video_state, tmp_path):
    repo = Path(json.loads(video_state["manifest"].read_text())["baseline_dir"])
    executable = repo / ".venv/bin/treeproof"
    executable.unlink()
    executable.symlink_to(tmp_path / "outside")
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "unsafe path" in result.stdout


def test_preflight_checks_expected_listing_without_exposing_output(video_state):
    manifest_path = video_state["manifest"]
    manifest = json.loads(manifest_path.read_text())
    manifest["baseline_expected_text"] = "fixture"
    manifest_path.write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode == 0, result.stdout + result.stderr

    manifest["baseline_expected_text"] = "missing-secret-marker"
    manifest_path.write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "baseline listing mismatch" in result.stdout
    assert "fixture" not in result.stdout
    assert "missing-secret-marker" not in result.stdout


@pytest.mark.parametrize("expected", ["", "  ", 42, "${secret}"])
def test_preflight_rejects_invalid_expected_listing(video_state, expected):
    manifest_path = video_state["manifest"]
    manifest = json.loads(manifest_path.read_text())
    manifest["baseline_expected_text"] = expected
    manifest_path.write_text(json.dumps(manifest))
    result = run_preflight(video_state)
    assert result.returncode != 0
    assert "invalid baseline expected text" in result.stdout


def test_recipe_validates_prior_typed_dispatch_result(video_state):
    recipe = json.loads(video_state["recipe"].read_text())
    steps = recipe["scenes"][1]["steps"]
    steps[0]["argv"].append("--json")
    steps[0]["bind"] = "session"
    steps.insert(
        1,
        {
            "type": "wait_evidence",
            "probe": "autodispatch_session",
            "subject": "${session.id}",
            "timeout": 60,
        },
    )
    steps.insert(0, {"type": "wait_ready", "timeout": 60})
    video_state["recipe"].write_text(json.dumps(recipe))
    result = subprocess.run(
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
    )
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    "subject", ["${later.id}", "${session.pane_id}", "${session}", "${secret}"]
)
def test_recipe_rejects_unresolved_or_wrong_type_result(video_state, subject):
    recipe = json.loads(video_state["recipe"].read_text())
    steps = recipe["scenes"][1]["steps"]
    steps[0]["argv"].append("--json")
    steps[0]["bind"] = "session"
    steps.insert(
        1,
        {
            "type": "wait_evidence",
            "probe": "autodispatch_session",
            "subject": subject,
            "timeout": 60,
        },
    )
    video_state["recipe"].write_text(json.dumps(recipe))
    result = subprocess.run(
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
    )
    assert result.returncode != 0
    assert "invalid evidence wait" in result.stdout
    assert "secret" not in result.stdout + result.stderr


def test_recipe_rejects_forward_and_duplicate_bindings(video_state):
    recipe = json.loads(video_state["recipe"].read_text())
    steps = recipe["scenes"][1]["steps"]
    steps[0]["argv"].append("--json")
    steps[0]["bind"] = "session"
    wait = {
        "type": "wait_evidence",
        "probe": "autodispatch_session",
        "subject": "${session.id}",
        "timeout": 60,
    }
    steps.insert(0, wait)
    video_state["recipe"].write_text(json.dumps(recipe))
    command = [
        sys.executable,
        str(ROOT / "video/generate.py"),
        "validate",
        str(video_state["recipe"]),
        "--sandbox",
        str(video_state["manifest"]),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode != 0
    assert "invalid evidence wait" in result.stdout
    assert "${session.id}" not in result.stdout + result.stderr
    steps.pop(0)
    steps.insert(1, dict(steps[0]))
    video_state["recipe"].write_text(json.dumps(recipe))
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode != 0
    assert "invalid result binding" in result.stdout
    assert "session" not in result.stdout + result.stderr


def test_live_capture_requires_sandbox_manifest(tmp_path):
    recipe = json.loads((ROOT / "video/scenarios/first.json").read_text())
    recipe_path = tmp_path / "recipe.json"
    recipe_path.write_text(json.dumps(recipe))
    run_dir = tmp_path / "run"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "capture",
            str(recipe_path),
            "--run-dir",
            str(run_dir),
            "--live",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "live capture requires --sandbox" in result.stdout
    assert not run_dir.exists()


def test_first_video_plan_lists_baseline_before_dispatch():
    recipe = json.loads((ROOT / "video/scenarios/first.json").read_text())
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
