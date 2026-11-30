"""The text Workdash hands to coding agents."""

from pathlib import Path
from typing import Any

from kajiki import FileLoader

_PROMPTS_DIR = Path(__file__).parent / "prompts"


def render_prompt(name: str, **values: Any) -> str:
    """Render a prompt template from the ``prompts`` directory.

    :param str name: The template file name, for example ``work_implement.txt``.
    :param values: The values of the ``${...}`` slots the template reads.
    """

    return _loader.import_(name)(values).render()


_loader = FileLoader(_PROMPTS_DIR)
