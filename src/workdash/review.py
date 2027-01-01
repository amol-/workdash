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
from .repo_worktree import verify_review_head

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
    with tempfile.TemporaryDirectory(prefix="workdash-review-") as temp_dir:
        attempt_document = Path(temp_dir) / "completion.md"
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
            else:
                document.parent.mkdir(parents=True, exist_ok=True)
                # Check writability without leaving a file behind while the agent runs.
                tempfile.TemporaryFile(dir=document.parent).close()
            attempt_document.unlink(missing_ok=True)
            prompt = build_review_prompt(
                item,
                attempt_document,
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
            verify_review_head(Path(cwd), context["headRefOid"], git=git)
            content = (
                attempt_document.read_text(encoding="utf-8", errors="replace")
                if attempt_document.is_file()
                else ""
            )
            outcome = content.splitlines()[0] if content else ""
            if outcome == "Review outcome: blocked by pending review":
                details = content.partition("\n")[2].strip()
                raise RuntimeError(
                    f"Review failed for {item.repo}#{item.number}: the pending review is on a "
                    "different commit or its commit could not be verified; resolve the pending "
                    "review on GitHub before retrying." + (f" {details}" if details else "")
                ) from last_error
            if outcome == "Review outcome: success":
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=document.parent, delete_on_close=False
                ) as report:
                    report.write(content)
                    report.close()
                    Path(report.name).replace(document)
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
