"""Reusable Textual widgets shared by the Workdash TUI screens."""

from __future__ import annotations

from collections.abc import Sequence

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from .config import WorkdashAgentChoice


class BusyScreen(ModalScreen[None]):
    """Modal status view shown while long-running callbacks execute."""

    DEFAULT_CSS = """
        #busy-shell {
            align: center middle;
            width: 40;
            height: 7;
            border: solid $accent;
            background: $surface;
        }
        #busy-message {
            width: 100%;
            content-align: center middle;
            text-style: bold;
        }
        """

    def __init__(self, *, message: str) -> None:
        super().__init__()
        self._message = message

    @property
    def message(self) -> str:
        return self._message

    @message.setter
    def message(self, message: str) -> None:
        self._message = message
        if self.is_mounted:
            self.query_one("#busy-message", Static).update(message)

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="busy-shell"):
            yield Static(self._message, id="busy-message", markup=False)


class ReviewDialog(ModalScreen[str | None]):
    """Modal dialog for choosing which analysis agent reviews the selected item."""

    DEFAULT_CSS = """
        #review-shell {
            align: center middle;
            width: 50;
            height: auto;
            max-height: 17;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        .review-line {
            width: 100%;
        }
        """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, *, choices: Sequence[WorkdashAgentChoice], dispatch: bool = False) -> None:
        super().__init__()
        self._choices = tuple(choices)
        self._dispatch = dispatch
        self._page = 0

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="review-shell"):
            yield Static(
                "Autodispatch with:" if self._dispatch else "Review with:", classes="review-line"
            )
            yield Static("")
            if self._dispatch and len(self._choices) > 9:
                yield Static(
                    f"(←/→) Page {self._page + 1} of {(len(self._choices) + 8) // 9}",
                    classes="review-line",
                )
            choices = (
                self._choices[self._page * 9 : (self._page + 1) * 9]
                if self._dispatch
                else self._choices
            )
            for index, choice in enumerate(choices, 1):
                key = str(index) if self._dispatch else choice.key
                yield Static(f"({key}) {choice.agent}", classes="review-line", markup=False)
            if not self._choices:
                yield Static(
                    "No compatible agents configured."
                    if self._dispatch
                    else "No analysis agents configured.",
                    classes="review-line",
                )
            yield Static("")
            yield Static("(Esc) Cancel", classes="review-line")

    def on_key(self, event) -> None:
        if self._dispatch:
            if event.key in ("left", "right"):
                self._page = max(
                    0,
                    min(
                        (len(self._choices) - 1) // 9,
                        self._page + (1 if event.key == "right" else -1),
                    ),
                )
                self.refresh(recompose=True)
                event.stop()
                return
            index = int(event.key) - 1 if event.key in "123456789" else -1
            index = self._page * 9 + index if index >= 0 else -1
            choice = self._choices[index] if 0 <= index < len(self._choices) else None
        else:
            choice = next((choice for choice in self._choices if choice.key == event.key), None)
        if choice is not None:
            event.stop()
            self.dismiss(choice.agent)

    def action_cancel(self) -> None:
        self.dismiss(None)


class YesNoDialog(ModalScreen[bool | None]):
    """Ask a yes/no question. Esc dismisses with None; each caller decides what that means."""

    DEFAULT_CSS = ReviewDialog.DEFAULT_CSS
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, prompt: str) -> None:
        super().__init__()
        self._prompt = prompt

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="review-shell"):
            yield Static(self._prompt, classes="review-line")
            yield Static("(y) Yes  (n) No  (Esc) Cancel", classes="review-line")

    def on_key(self, event) -> None:
        if event.key in ("y", "n"):
            event.stop()
            self.dismiss(event.key == "y")

    def action_cancel(self) -> None:
        self.dismiss(None)
