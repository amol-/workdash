"""Capture recipes for the website."""

# A tall viewport makes Zellij split below the dashboard rather than beside it.
_DISPATCH_SIZE = (110, 36)
_DISPATCH = [
    ("until", ("IS 42", 30)),
    ("keys", "d"),
    ("until", ("Autodispatch with:", 10)),
    ("keys", "1"),
    ("until", ("developing (implement)", 30)),
    ("keys", "m"),
    ("until", ("[automerge]", 10)),
    # Keep the dashboard visible long enough to capture the implementation checkpoint.
    ("hold", 0.5),
    # Visit the project tab, focus the agent below its empty pane, then move it
    # into the previous tab so the viewer can see both Workdash and Claude Code.
    ("keys", "\x142"),
    ("until", ("Claude Code", 10)),
    ("keys", "\x1bj\x14["),
    ("until", ("Checking the README link and the example", 10)),
]

SHOTS = {
    "dashboard": ("index.html", (110, 28), [("wait", 15)], False),
    "dashboard-progress": ("agentic.html", _DISPATCH_SIZE, [*_DISPATCH, ("wait", 2)], False),
    "og-card": ("index.html", (110, 28), [("wait", 15)], False),
    "analyze-dialog": ("work.html", (110, 28), [("wait", 15), ("keys", "a"), ("wait", 3)], False),
    "analysis-viewer": (
        "work.html",
        (110, 28),
        [("wait", 15), ("keys", "a"), ("wait", 2), ("keys", "a"), ("hold", 8)],
        False,
    ),
    "viewer": (
        "work.html",
        (110, 40),
        [("wait", 15), ("keys", "v"), ("wait", 2), ("keys", "v"), ("hold", 5)],
        False,
    ),
    "agent-session": (
        "work.html",
        (110, 28),
        [
            ("wait", 15),
            ("keys", "c"),
            ("wait", 2),
            ("keys", "1"),
            ("until", ("Ready to work together.", 30)),
            ("hold", 1),
        ],
        False,
    ),
    "branchdiff": (
        "review.html",
        (110, 28),
        [("wait", 15), ("keys", "c"), ("wait", 2), ("keys", "d"), ("hold", 8)],
        False,
    ),
    "code-menu": ("work.html", (110, 28), [("wait", 15), ("keys", "c"), ("wait", 3)], False),
    "loop": (
        "agentic.html",
        _DISPATCH_SIZE,
        [
            *_DISPATCH,
            ("require-stacked-panes", ("workdash tui", "code_demo_project_42")),
            ("until", ("(closed)", 120)),
            ("hold", 1),
        ],
        True,
    ),
}
