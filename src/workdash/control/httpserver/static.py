"""Analysis and artifact controllers for the Workdash control HTTP surface."""

from __future__ import annotations

import json
import mimetypes
import os
import stat
from contextlib import ExitStack
from pathlib import Path

from tg import TGController, expose, request, response
from webob.exc import HTTPNotFound

from ... import launcher
from ..session import WorkdashControlError, WorkdashSession
from .middleware import require_get_method


class AnalysisController(TGController):
    """Serves the cached analysis of one item as markdown or rendered HTML."""

    def __init__(self, workdash_session: WorkdashSession, item_id: str) -> None:
        self._session = workdash_session
        self._item_id = item_id

    @expose(content_type="text/markdown")
    def _default(self, *path):
        if path:
            require_get_method()
            raise HTTPNotFound(detail="Unknown endpoint.")
        return self._serve(html=False)

    @expose(content_type="text/html")
    def html(self):
        return self._serve(html=True)

    def _serve(self, *, html: bool) -> bytes:
        require_get_method(browser_read=True)
        try:
            analysis = self._session.load_cached_analysis(self._item_id)
            if analysis is None:
                raise HTTPNotFound(detail="No cached analysis for this item.")
            return (launcher.render_analysis_html(analysis) if html else analysis).encode("utf-8")
        except WorkdashControlError:
            raise
        except (OSError, ValueError, RuntimeError):
            raise HTTPNotFound(detail="Artifact not found.") from None


class ArtifactController(TGController):
    """Serve per-item artifacts; static hosting would reopen paths instead of using pinned descriptors."""

    def __init__(self, workdash_session: WorkdashSession, item_id: str) -> None:
        self._session = workdash_session
        self._item_id = item_id

    @expose()
    def _default(self, *parts):
        require_get_method(browser_read=True)
        # Dispatch drops empty segments; only the listing accepts a trailing slash.
        raw_path = request.path_info
        if "//" in raw_path or (
            parts
            and (
                raw_path.endswith("/")
                or parts[0] != ".workdash"
                or any(p in (".", "..", "") for p in parts)
            )
        ):
            raise HTTPNotFound(detail="Artifact not found.")
        try:
            item = self._session.require_item(self._item_id)
            with ExitStack() as stack:
                selected = self._session.pin_item_worktree(item, stack)
                if selected is None:
                    raise HTTPNotFound(detail="Worktree not found.")
                worktree, fd = selected
                worktree = worktree.resolve(strict=True)
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                fd = os.open(".workdash", flags, dir_fd=fd)
                stack.callback(os.close, fd)
                root = worktree / ".workdash"
                if not parts:
                    entries = self._list_entries(fd, root, flags)
                    response.content_type = "application/json"
                    return json.dumps({"ok": True, "result": {"entries": entries}}).encode()
                if len(parts) < 2:
                    raise HTTPNotFound(detail="Artifact not found.")
                # Resolve aliases first, then reopen only beneath the pinned root without links.
                resolved = (root.joinpath(*parts[1:])).resolve(strict=True).relative_to(root)
                if not resolved.parts:
                    raise HTTPNotFound(detail="Artifact not found.")
                for part in resolved.parts[:-1]:
                    fd = os.open(part, flags, dir_fd=fd)
                    stack.callback(os.close, fd)
                fd = os.open(
                    resolved.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
                )
                with os.fdopen(fd, "rb") as artifact:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise HTTPNotFound(detail="Artifact not found.")
                    content = artifact.read()
                content_type, encoding = mimetypes.guess_type(parts[-1])
                if encoding == "gzip" and content_type == "image/svg+xml":
                    response.headers["Content-Encoding"] = encoding
                elif encoding == "bzip2":
                    content_type = "application/x-bzip2"
                elif encoding:
                    content_type = mimetypes.types_map.get(Path(parts[-1]).suffix.lower())
                response.content_type = content_type or "application/octet-stream"
                response.headers["Content-Security-Policy"] = (
                    "sandbox; default-src 'none'; img-src http: https: data:; "
                    "style-src 'unsafe-inline'"
                )
                response.headers["X-Content-Type-Options"] = "nosniff"
                return content
        except WorkdashControlError:
            raise
        except (OSError, ValueError, RuntimeError):
            raise HTTPNotFound(detail="Artifact not found.") from None

    @staticmethod
    def _list_entries(fd: int, root: Path, flags: int) -> list[str]:
        entries = []
        for name in os.listdir(fd):
            try:
                with ExitStack() as entry_stack:
                    directories = [fd]
                    pending = [name]
                    links = 0
                    while pending:
                        part = pending.pop(0)
                        if part in ("", "."):
                            continue
                        if part == "..":
                            if len(directories) == 1:
                                raise ValueError("Symlink escapes artifact root")
                            directories.pop()
                            continue
                        info = os.stat(part, dir_fd=directories[-1], follow_symlinks=False)
                        if stat.S_ISLNK(info.st_mode):
                            links += 1
                            if links > 40:
                                raise ValueError("Too many symlinks")
                            target = os.readlink(part, dir_fd=directories[-1])
                            if os.path.isabs(target):
                                target = str(Path(target).relative_to(root))
                                directories = directories[:1]
                            pending = target.split("/") + pending
                        elif pending:
                            child = os.open(part, flags, dir_fd=directories[-1])
                            entry_stack.callback(os.close, child)
                            directories.append(child)
            except (OSError, ValueError):
                continue
            entries.append(name)
        entries.sort()
        return entries
