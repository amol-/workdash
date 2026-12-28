"""One-shot autonomous pull request reviews."""

import logging
import tempfile
import threading
import time
from pathlib import Path

from .agent_context import render_github_context
from .analyzer import Analyzer
from .git import GitHelper
from .log_diagnostics import safe_error
from .models import WorkItem, WorkItemType
from .prompt_templates import render_prompt

logger = logging.getLogger(__name__)


def review_pull_request(
    item: WorkItem,
    *,
    context: dict,
    cwd: str,
    tokens: list[str],
    document: Path,
    git: GitHelper,
    zellij_session: str,
    group: str | None,
    pane_callback=None,
    stop_event: threading.Event | None = None,
    review_round: int = 0,
) -> dict:
    """Run a review and return the fresh completion document."""
    # The document lives in the item's own worktree, so that repository — not
    # the temporary review checkout — excludes review documents from staging.
    exclude = git.get_git_path("info/exclude", document.parents[2])
    pattern = "/.workdash/reviews/review-*.md"
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if pattern not in existing.splitlines():
        with exclude.open("a", encoding="utf-8") as file:
            if existing and not existing.endswith("\n"):
                file.write("\n")
            file.write(f"{pattern}\n")
    document.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="workdash-review-") as temp_dir:
        context_file = Path(temp_dir) / "github-context.txt"
        context_file.write_text(render_github_context(context, WorkItemType.PR), encoding="utf-8")
        output_file = Path(temp_dir) / "previous-output.txt"
        analyzer = Analyzer()
        output = ""
        last_error = None
        for attempt in range(10):
            if stop_event is not None and stop_event.is_set():
                return {"status": "stopped", "item_id": f"{item.repo}#PR-{item.number}"}
            last_error = None
            if attempt:
                output_file.write_text(output, encoding="utf-8")
            document.unlink(missing_ok=True)
            prompt = build_review_prompt(
                item,
                document,
                context_file=context_file,
                previous_output=output_file if attempt else None,
                review_round=review_round,
            )
            try:
                output = analyzer._run_analysis_command(
                    item=item,
                    prompt=prompt,
                    command_tokens=tokens,
                    cwd=cwd,
                    work_action="review",
                    zellij_session=zellij_session,
                    group=group,
                    **({"pane_callback": pane_callback} if pane_callback else {}),
                )
            except RuntimeError as error:
                last_error = error
                output = str(error)
            content = (
                document.read_text(encoding="utf-8", errors="replace") if document.is_file() else ""
            )
            if content and content.splitlines()[0] == "Review outcome: success":
                return {
                    "status": "reviewed",
                    "item_id": f"{item.repo}#PR-{item.number}",
                    "document_path": str(document),
                    "content": content,
                }
            failure = (
                f"review outcome not confirmed: {content}"
                if content
                else "completion document missing or empty"
            )
            logger.warning(
                "Review attempt %d for %s#%s failed: %s%s",
                attempt + 1,
                item.repo,
                item.number,
                failure,
                f"; agent error: {safe_error(last_error)}" if last_error is not None else "",
            )
            if attempt < 9:
                output = f"{output}\n\nCompletion document: {content}" if content else output
                time.sleep(min(2**attempt, 30))

    if last_error is not None:
        failure += f"; last agent error: {last_error}"
    elif output:
        failure += f"; last agent output: {output}"
    raise RuntimeError(
        f"Review failed for {item.repo}#{item.number} after 10 attempts: {failure}"
    ) from last_error


def build_review_prompt(
    item: WorkItem,
    document: Path,
    *,
    context_file: Path,
    previous_output: Path | None = None,
    review_round: int = 0,
) -> str:
    """Return the prompt one review attempt runs with.

    The GitHub context is read from ``context_file`` rather than inlined, so the
    caller writes the file before the review runs.

    :param WorkItem item: The pull request to review.
    :param Path document: Completion document the review must write.
    :param Path context_file: File holding the GitHub context the review reads.
    :param Path | None previous_output: Output of a failed attempt, when retrying.
    :param int review_round: How many implement actions Workdash has dispatched for
        this work. From the third review loop onward the prompt tells the reviewer to
        report CRITICAL findings only.
    """

    prompt = render_prompt(
        "review_pull_request.txt", url=item.url, document=document, review_round=review_round
    )
    prompt += render_prompt("section_review_context.txt", context_file=context_file).rstrip("\n")
    if previous_output is None:
        return prompt
    retry_note = render_prompt("section_review_retry.txt", output_file=previous_output)
    return f"{prompt}\n\n{retry_note.rstrip()}"
