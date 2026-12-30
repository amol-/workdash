from workdash import config

from .steps.setup import setup_cli  # noqa: F401


def test_wizard_requires_launch_agent_after_analysis_only_agent(setup_cli):  # noqa: F811
    (setup_cli["bin"] / "claude").unlink()
    answers = [
        ("Agents for analyze", "aider --yes"),
        ("Agent name", "analyzer"),
        ("Agents for analyze", "Enter"),
        ("Agents for code", "Enter"),
        ("Agents for code", "aider"),
        ("Agent name", "coder"),
        ("Agents for code", "Enter"),
        ("Conversational agent", "1"),
    ]
    status, output = setup_cli["run"](["--configure"], answers)
    assert status == 0, output
    assert "The conversational agent needs an executable launch command" in output
    saved = config.load_config(setup_cli["path"]).require_valid()
    assert saved.agents["analyzer"].analyze == "aider --yes"
    assert not saved.agents["analyzer"].launch
    assert saved.agents["coder"].launch == "aider"
    assert saved.conversational_agent == "coder"
