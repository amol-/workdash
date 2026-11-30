"""The text Workdash hands to coding agents."""

from pathlib import Path
from typing import Any

from kajiki import FileLoader

_PROMPTS_DIR = Path(__file__).parent / "prompts"


def render_prompt(name: str, **values: Any) -> str:
    """Render a prompt template from the ``prompts`` directory.

    Blank lines above a ``%`` tag are swallowed, so a blank line that must reach the
    prompt sits directly below ``%end`` or ``%if``.

    :param str name: The template file name, for example ``launch_issue.txt``.
    :param values: The values of the ``${...}`` slots the template reads.
    """

    return _loader.import_(name)(values).render()


_loader = FileLoader(_PROMPTS_DIR)
