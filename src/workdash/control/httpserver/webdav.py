"""Joplin sync projection of repository analyses and notes."""

import hashlib
import json
import logging
import os
import re
import time
from contextlib import suppress
from datetime import UTC, datetime
from email.utils import formatdate
from pathlib import Path
from stat import S_ISREG
from urllib.parse import quote
from xml.etree import ElementTree as ET

from ...analysis_cache import sanitize_cache_filename_component
from ...log_diagnostics import safe_error

logger = logging.getLogger("workdash.control")
_NOTEBOOK_RECORDS = ".joplin-notebooks"
_MAX_LOCAL_COMPONENT_BYTES = 255


def serve_webdav(
    environ, start_response, cache_root: Path, dashboard_repos: set[str], sync_state: dict
):
    method = environ["REQUEST_METHOD"]
    path = environ.get("PATH_INFO", "").removeprefix("/webdav").strip("/")
    try:
        entries, writable, note_paths = _sync_projection(
            cache_root,
            {repo for repo in dashboard_repos if _is_repository_identity(repo)},
            sync_state,
            method,
            path,
            environ.get("HTTP_DEPTH", "infinity"),
        )
    except (OSError, UnicodeError) as error:
        logger.error("Unable to project repository knowledge: %s", safe_error(error))
        content = b"Unable to read repository knowledge; retry sync."
        start_response(
            "503 Service Unavailable",
            [("Content-Type", "text/plain"), ("Content-Length", str(len(content)))],
        )
        return [content]

    headers = [("DAV", "1"), ("Allow", "OPTIONS, GET, HEAD, PROPFIND, PUT, DELETE, MKCOL")]

    status = "200 OK"
    content = b""
    if method == "OPTIONS":
        pass
    elif path in note_paths and note_paths[path] is None:
        status = "403 Forbidden"
    elif method in ("GET", "HEAD") and path in entries and entries[path][0] is not None:
        content, modified = entries[path]
        headers += [
            ("Content-Type", "application/octet-stream"),
            ("Last-Modified", formatdate(modified, usegmt=True)),
        ]
    elif method == "PROPFIND" and path in entries:
        ET.register_namespace("d", "DAV:")
        root = ET.Element("{DAV:}multistatus")
        names = [path]
        if environ.get("HTTP_DEPTH", "infinity") != "0" and entries[path][0] is None:
            prefix = path + "/" if path else ""
            names += [
                name
                for name in entries
                if name.startswith(prefix) and name != path and "/" not in name[len(prefix) :]
            ]
        for name in names:
            data, modified = entries[name]
            node = ET.SubElement(root, "{DAV:}response")
            ET.SubElement(node, "{DAV:}href").text = (
                "/webdav/" + quote(name) + ("/" if data is None and name else "")
            )
            propstat = ET.SubElement(node, "{DAV:}propstat")
            prop = ET.SubElement(propstat, "{DAV:}prop")
            resource = ET.SubElement(prop, "{DAV:}resourcetype")
            if data is None:
                ET.SubElement(resource, "{DAV:}collection")
            if not path and name in sync_state.get("changes", {}):
                timestamp = sync_state["changes"][name][1] / 1000
                last_modified = datetime.fromtimestamp(timestamp, UTC).isoformat(
                    timespec="milliseconds"
                )
            else:
                last_modified = formatdate(modified, usegmt=True)
            ET.SubElement(prop, "{DAV:}getlastmodified").text = last_modified
            ET.SubElement(prop, "{DAV:}getcontentlength").text = str(len(data or b""))
            ET.SubElement(
                prop, "{DAV:}getetag"
            ).text = f'"{hashlib.md5(data or b"", usedforsecurity=False).hexdigest()}"'
            ET.SubElement(propstat, "{DAV:}status").text = "HTTP/1.1 200 OK"
        content = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        headers.append(("Content-Type", "application/xml; charset=utf-8"))
        status = "207 Multi-Status"
    elif method == "PUT" and path == "info.json":
        try:
            data = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
            info = json.loads(data)
            if (
                info["version"] != 3
                or info["revisionServiceEnabled"]["value"] is not False
                or info["e2ee"]["value"] is not False
                or info["masterKeys"]
                or info["activeMasterKeyId"]["value"]
                or info["ppk"]["value"] is not None
                or info["noteLockKey"] is not None
            ):
                raise ValueError("Unsupported sync settings")
            status = "204 No Content"
        except (ValueError, KeyError, TypeError):
            status = "403 Forbidden"
    elif method in ("PUT", "DELETE", "MKCOL") and "/" in path:
        status = _write_direct(environ, method, path, writable)
    elif (method == "PUT" and re.fullmatch(r"[0-9a-f]{32}\.md", path)) or (
        method == "DELETE" and path in note_paths
    ):
        status = _write_joplin_item(
            environ, method, path, cache_root, entries, writable, note_paths
        )
    elif method in ("PUT", "MKCOL", "DELETE"):
        status = "403 Forbidden"
    else:
        status = "404 Not Found"
    if method in ("PUT", "DELETE", "MKCOL") and status.startswith(("201", "204")):
        sync_state.pop("items", None)
    headers.append(("Content-Length", str(len(content))))
    start_response(status, headers)
    return [b"" if method == "HEAD" else content]


def _sync_projection(cache_root, dashboard_repos, sync_state, method, path, depth):
    if dashboard_repos != sync_state.get("dashboard_repos"):
        sync_state.pop("items", None)
        sync_state["dashboard_repos"] = dashboard_repos
    cached = sync_state.get("items", {}).get(path)
    if method in ("GET", "HEAD") and cached:
        data, modified, source, metadata, signature = cached
        stat = None
        if source and not any(p.is_symlink() for p in (source, *source.parents)):
            with suppress(OSError):
                stat = source.stat()
        current = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size) if stat else None
        if metadata:
            current = (current, _file_signature(metadata))
        if source is None or current == signature:
            entries, writable, note_paths = {path: (data, modified)}, {}, {}
        else:
            cached = None
    if method not in ("GET", "HEAD") or not cached:
        root_listing = method == "PROPFIND" and not path and depth != "0"
        publish_after_ms = None
        if root_listing:
            publish_after_ms = max(
                sync_state.get("clock", 0),
                max((stamp for _, stamp in sync_state.get("changes", {}).values()), default=0),
            )
        entries, writable, note_paths, sources = _project_knowledge(
            cache_root,
            dashboard_repos,
            path if method in ("GET", "HEAD", "PROPFIND") else None,
            method == "PROPFIND" and depth != "0",
            publish_after_ms,
        )
        if root_listing or method in ("GET", "HEAD"):
            items = {}
            changes = sync_state.setdefault("changes", {})
            fingerprints = {
                name: hashlib.md5(data, usedforsecurity=False).digest()
                for name, (data, _) in entries.items()
                if data is not None
                and re.fullmatch(r"[0-9a-f]{32}\.md", name)
                and (root_listing or name == path)
            }
            now_ms = time.time_ns() // 1_000_000
            # Joplin compares listing timestamps, including for backdated edits.
            if any(
                name not in changes or changes[name][0] != digest
                for name, digest in fingerprints.items()
            ):
                sync_state["clock"] = max(now_ms, sync_state.get("clock", 0) + 1)
            for name, digest in fingerprints.items():
                source, metadata, published_at_ms = sources.get(name, (None, None, 0))
                stat = source.stat() if source else None
                previous = changes.get(name)
                if previous is None:
                    # Cap future file mtimes, but honor the publication time below.
                    changed_at = (
                        stat.st_ctime_ns // 1_000_000
                        if stat
                        else min(int(entries[name][1] * 1000), now_ms)
                    )
                elif previous[0] != digest:
                    changed_at = stat.st_ctime_ns // 1_000_000 if stat else sync_state["clock"]
                    changed_at = max(changed_at, previous[1] + 1)
                else:
                    changed_at = previous[1]
                changes[name] = (digest, max(changed_at, published_at_ms))
                timestamp = (
                    datetime.fromtimestamp(changes[name][1] / 1000, UTC)
                    .isoformat(timespec="milliseconds")
                    .replace("+00:00", "Z")
                )
                data, modified = entries[name]
                before, separator, after = data.rpartition(b"\nupdated_time: ")
                data = before + separator + timestamp.encode() + after[after.index(b"\n") :]
                entries[name] = (data, modified)
                signature = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size) if stat else None
                if metadata:
                    signature = (signature, _file_signature(metadata))
                if name not in note_paths or note_paths[name] is not None:
                    items[name] = (*entries[name], source, metadata, signature)
            if root_listing:
                sync_state["items"] = items
                sync_state["changes"] = {name: changes[name] for name in fingerprints}
            else:
                sync_state.setdefault("items", {}).pop(path, None)
                sync_state["items"].update(items)
    return entries, writable, note_paths


def _is_repository_identity(repo):
    parts = repo.split("/")
    if len(parts) != 2 or any(part in ("", ".", "..") for part in parts):
        return False
    if any(len(os.fsencode(part)) > _MAX_LOCAL_COMPONENT_BYTES for part in parts):
        logger.warning(f"Skipping Joplin notebook for {repo!r}: local path is too long")
        return False
    return True


def _notebook_publication_ms(record, *, publish_after_ms=None):
    if any(directory.is_symlink() for directory in record.parents[:3]):
        return None
    if publish_after_ms is not None:
        # Preserve the first publication time so a sync cursor cannot skip this notebook.
        record.parent.mkdir(parents=True, exist_ok=True)
        with suppress(FileExistsError), record.open("xb") as marker:
            published_ns = max(time.time_ns() // 1_000_000, publish_after_ms + 1) * 1_000_000
            os.utime(marker.fileno(), ns=(published_ns, published_ns))
    with suppress(FileNotFoundError):
        info = record.lstat()
        if S_ISREG(info.st_mode):
            return info.st_mtime_ns // 1_000_000
    return None


def _file_signature(path):
    if path.is_symlink():
        return None
    with suppress(OSError):
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size
    return None


def _write_direct(environ, method, path, writable):
    parts = path.split("/")
    destination = None
    if len(parts) >= 3 and parts[1] in ("notes", "memory"):
        repo = next(
            (
                repo
                for repo in writable.values()
                if repo.name == parts[0].partition("__")[2]
                and repo.parent.name == parts[0].partition("__")[0]
                and repo.parent.parent.name == parts[1]
            ),
            None,
        )
        if repo and all(part not in ("", ".", "..") for part in parts[2:]):
            candidate = repo.joinpath(*parts[2:])
            if (
                (candidate.parent.is_dir() or candidate.parent == repo)
                and candidate.resolve().is_relative_to(repo.resolve())
                and not any(
                    p.is_symlink() for p in (candidate, *candidate.parents) if p != repo.parent
                )
            ):
                destination = candidate
    try:
        if destination is None:
            raise ValueError("Read-only path")
        if method == "MKCOL":
            if destination.parent == repo:
                repo.mkdir(parents=True, exist_ok=True)
            destination.mkdir()
            status = "201 Created"
        elif method == "DELETE":
            if destination.is_dir():
                destination.rmdir()
            else:
                destination.unlink()
            status = "204 No Content"
        else:
            exists = destination.exists()
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(
                environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
            )
            status = "204 No Content" if exists else "201 Created"
    except (ValueError, OSError):
        status = "403 Forbidden"
    return status


def _write_joplin_item(environ, method, path, cache_root, entries, writable, note_paths):
    try:
        if method == "DELETE":
            note_paths[path].unlink()
            return "204 No Content"
        data = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0)).decode("utf-8")
        text, metadata = data.rsplit("\n\n", 1)
        title, _, body = text.partition("\n\n")
        fields = dict(line.split(": ", 1) for line in metadata.splitlines() if ": " in line)
        root = writable[fields["parent_id"]]
        if (
            fields.get("type_") != "1"
            or fields.get("id") != path[:-3]
            or fields.get("encryption_applied", "0") != "0"
            or fields.get("markup_language", "1") != "1"
            or fields.get("is_todo", "0") != "0"
        ):
            raise ValueError("Not a note")
        if path in entries and path not in note_paths:
            raise ValueError("Read-only item")
        if path in note_paths and not note_paths[path].is_relative_to(root):
            raise ValueError("Cannot move note")
        origin = hashlib.md5(
            f"{root.relative_to(cache_root.parent).as_posix()}:{path}".encode(),
            usedforsecurity=False,
        ).hexdigest()
        destination = note_paths.get(path, root / f"{path[:-3]}--{origin}.md")
        if destination.is_symlink() or not destination.resolve().is_relative_to(root.resolve()):
            raise ValueError("Invalid note path")
        if fields.get("deleted_time", "0") != "0":
            if path not in note_paths:
                raise ValueError("Unknown note")
            destination.unlink()
            return "204 No Content"
        body = f"<!-- workdash-title: {json.dumps(title)} -->\n{body}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(body, encoding="utf-8")
        status = "204 No Content" if path in note_paths else "201 Created"
    except (ValueError, KeyError, UnicodeError, OSError):
        status = "403 Forbidden"
    return status


def _project_knowledge(
    cache_root: Path,
    dashboard_repos: set[str],
    requested: str | None,
    listing: bool,
    publish_after_ms: int | None,
):
    entries = {
        "": (None, 0),
        ".sync": (None, 0),
        ".resource": (None, 0),
        "locks": (None, 0),
        "temp": (None, 0),
        ".sync/version.txt": (b"2", 0),
        "info.json": (
            json.dumps(
                {
                    "version": 3,
                    "e2ee": {"value": False, "updatedTime": 0},
                    "activeMasterKeyId": {"value": "", "updatedTime": 0},
                    "masterKeys": [],
                    "noteLockKey": None,
                    "syncMigrationId": "",
                    "ppk": {"value": None, "updatedTime": 0},
                    "appMinVersion": "3.7.0",
                    "revisionServiceEnabled": {"value": False, "updatedTime": 0},
                    "revisionServiceTtlDays": {"value": 90, "updatedTime": 0},
                }
            ).encode(),
            0,
        ),
    }

    def needed(name):
        return name == requested or (
            listing
            and requested is not None
            and name.startswith(requested + "/" if requested else "")
            and "/" not in name[len(requested) + bool(requested) :]
        )

    root_id = hashlib.md5(b"workdash", usedforsecurity=False).hexdigest()
    entries[f"{root_id}.md"] = (_serialize_item("Workdash", root_id, "", 0), 0)
    repositories = {}
    note_paths = {}
    sources = {}
    for repo, kind, number, analysis, metadata, modified in _discover_analyses(cache_root):
        repositories[repo] = max(modified, repositories.get(repo, 0))
        note_id = hashlib.md5(
            f"analysis:{repo}:{kind}:{number}".encode(), usedforsecurity=False
        ).hexdigest()
        parent_id = hashlib.md5(f"analyses:{repo}".encode(), usedforsecurity=False).hexdigest()
        item_name = f"{note_id}.md"
        sources[item_name] = (analysis, metadata, 0)
        try:
            data = (
                _serialize_item(
                    f"{kind}-{number}",
                    note_id,
                    parent_id,
                    modified,
                    analysis.read_text(encoding="utf-8"),
                )
                if needed(item_name)
                else b""
            )
            entries[item_name] = (data, modified)
        except (OSError, UnicodeError):
            pass
        virtual_analysis = f"{repo.replace('/', '__')}/analyses/{kind}-{number}.md"
        with suppress(OSError):
            entries[virtual_analysis] = (
                analysis.read_bytes() if needed(virtual_analysis) else b"",
                modified,
            )

    for owner_dir, repo_dir in _discover_repository_dirs(cache_root.parent / "notes"):
        repo = f"{owner_dir.name}/{repo_dir.name}"
        repositories[repo] = max(repo_dir.stat().st_mtime, repositories.get(repo, 0))

    notebook_records = cache_root.parent / _NOTEBOOK_RECORDS
    # Keep dashboard-only notebooks after refreshes without republishing disk-backed ones.
    notes_publication_ms = {}
    if not notebook_records.is_symlink():
        for owner_dir, repo_dir in _discover_repository_dirs(notebook_records):
            repo = f"{owner_dir.name}/{repo_dir.name}"
            if _is_repository_identity(repo):
                published_ms = _notebook_publication_ms(repo_dir / "notes")
                if published_ms is not None:
                    notes_publication_ms[repo] = published_ms
    for repo in dashboard_repos - repositories.keys() - notes_publication_ms.keys():
        published_ms = _notebook_publication_ms(
            notebook_records / repo / "notes", publish_after_ms=publish_after_ms
        )
        notes_publication_ms[repo] = published_ms or 0

    writable = _project_notebooks(
        cache_root,
        root_id,
        repositories,
        notes_publication_ms,
        entries,
        note_paths,
        needed,
        sources,
        publish_after_ms,
    )
    return entries, writable, note_paths, sources


def _project_notebooks(
    cache_root,
    root_id,
    disk_repositories,
    notes_publication_ms,
    entries,
    note_paths,
    needed,
    sources,
    publish_after_ms,
):
    writable = {}
    for repo in sorted(notes_publication_ms.keys() | disk_repositories.keys()):
        repo_published_ms = notes_publication_ms.get(repo, 0)
        repo_modified = max(repo_published_ms / 1000, disk_repositories.get(repo, 0))
        notebook_id = hashlib.md5(f"repo:{repo}".encode(), usedforsecurity=False).hexdigest()
        virtual_repo = repo.replace("/", "__")
        sources[f"{notebook_id}.md"] = (None, None, repo_published_ms)
        entries[f"{notebook_id}.md"] = (
            _serialize_item(virtual_repo, notebook_id, root_id, repo_modified),
            repo_modified,
        )
        entries[virtual_repo] = (None, repo_modified)
        categories = ("analyses", "notes", "memory") if repo in disk_repositories else ("notes",)
        for category in categories:
            repo_dir = cache_root.parent / category / repo
            memory_published_ms = 0
            if category == "memory":
                if repo_dir.parent.is_symlink() or repo_dir.is_symlink() or not repo_dir.is_dir():
                    continue
                if repo in notes_publication_ms:
                    # Previously hidden memory must be newer than the client's last sync.
                    record = cache_root.parent / _NOTEBOOK_RECORDS / repo / "memory"
                    memory_published_ms = (
                        _notebook_publication_ms(record, publish_after_ms=publish_after_ms) or 0
                    )
            child_id = hashlib.md5(f"{category}:{repo}".encode(), usedforsecurity=False).hexdigest()
            modified = max(repo_modified, memory_published_ms / 1000)
            if repo_dir.is_dir() and not repo_dir.is_symlink():
                modified = max(modified, repo_dir.stat().st_mtime)
            sources[f"{child_id}.md"] = (None, None, max(repo_published_ms, memory_published_ms))
            entries[f"{child_id}.md"] = (
                _serialize_item(category, child_id, notebook_id, modified),
                modified,
            )
            entries[f"{virtual_repo}/{category}"] = (None, modified)
            if category == "analyses":
                continue
            if repo_dir.parent.is_symlink() or repo_dir.is_symlink():
                continue
            writable[child_id] = repo_dir
            if not repo_dir.is_dir():
                continue
            for note_path, modified, is_directory in _discover_notes(repo_dir):
                if is_directory:
                    entries[
                        f"{virtual_repo}/{category}/{note_path.relative_to(repo_dir).as_posix()}"
                    ] = (None, modified)
                    continue
                virtual_name = (
                    f"{virtual_repo}/{category}/{note_path.relative_to(repo_dir).as_posix()}"
                )
                with suppress(OSError):
                    entries[virtual_name] = (
                        note_path.read_bytes() if needed(virtual_name) else b"",
                        modified,
                    )
                if note_path.suffix != ".md":
                    continue
                relative = note_path.relative_to(repo_dir)
                encoded = re.fullmatch(r"([0-9a-f]{32})--([0-9a-f]{32})\.md", relative.as_posix())
                origin = hashlib.md5(
                    f"{category}/{repo}:{encoded[1]}.md".encode() if encoded else b"",
                    usedforsecurity=False,
                ).hexdigest()
                note_id = (
                    encoded[1]
                    if encoded and encoded[2] == origin
                    else hashlib.md5(
                        f"{category}:{repo}:{relative.as_posix()}".encode(),
                        usedforsecurity=False,
                    ).hexdigest()
                )
                data = b""
                item_path = f"{note_id}.md"
                note_paths[item_path] = note_path if item_path not in note_paths else None
                sources[item_path] = (note_path, None, memory_published_ms)
                if needed(item_path):
                    try:
                        body = note_path.read_text(encoding="utf-8")
                    except (OSError, UnicodeError):
                        continue
                    first_line, _, rest = body.partition("\n")
                    if first_line.startswith("<!-- workdash-title: ") and first_line.endswith(
                        " -->"
                    ):
                        try:
                            title = json.loads(first_line[21:-4])
                            if not isinstance(title, str):
                                raise ValueError
                            body = rest
                        except (ValueError, json.JSONDecodeError):
                            title = note_path.stem
                    else:
                        title = (
                            first_line[2:].strip()
                            if first_line.startswith("# ")
                            else note_path.stem
                        )
                    data = _serialize_item(title, note_id, child_id, modified, body)
                entries[item_path] = (data, modified)

    return writable


def _discover_analyses(cache_root: Path):
    analyses = cache_root / "analyses"
    for metadata in sorted(analyses.glob("*.json")):
        try:
            if metadata.is_symlink():
                continue
            item = json.loads(metadata.read_text(encoding="utf-8"))["work_item"]
            repo = item["repo"]
            if not isinstance(repo, str) or not isinstance(item["item_type"], str):
                continue
            owner, name = repo.split("/")
            number = item["number"]
            kind = {"issue": "ISSUE", "pr": "PR"}[item["item_type"].lower()]
            if not owner or not name or type(number) is not int or number < 1:
                continue
            prefix = f"{sanitize_cache_filename_component(owner)}_{sanitize_cache_filename_component(name)}_{kind}"
            if metadata.name != f"{prefix}{number}.json":
                continue
            analysis = analyses / f"{prefix}-{number}.md"
            if analysis.is_symlink() or not analysis.is_file():
                continue
            modified = analysis.stat().st_mtime
        except (ValueError, KeyError, TypeError, UnicodeError):
            continue
        yield repo, kind, number, analysis, metadata, modified


def _discover_repository_dirs(root: Path):
    for owner_dir in sorted(root.iterdir()) if root.is_dir() else ():
        if owner_dir.is_symlink() or not owner_dir.is_dir():
            continue
        for repo_dir in sorted(owner_dir.iterdir()):
            if not repo_dir.is_symlink() and repo_dir.is_dir():
                yield owner_dir, repo_dir


def _discover_notes(repo_dir: Path):
    pending = [repo_dir]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as scan:
            entries = sorted(scan, key=lambda entry: entry.name, reverse=True)
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                path = Path(entry.path)
                yield path, entry.stat(follow_symlinks=False).st_mtime, True
                pending.append(path)
            elif entry.is_file(follow_symlinks=False):
                yield Path(entry.path), entry.stat(follow_symlinks=False).st_mtime, False


def _serialize_item(title: str, item_id: str, parent_id: str, modified: float, body=None):
    timestamp = (
        datetime.fromtimestamp(modified, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    if body is None:
        return (
            f"{title}\n\nid: {item_id}\ncreated_time: {timestamp}\nupdated_time: {timestamp}\n"
            f"user_created_time: {timestamp}\nuser_updated_time: {timestamp}\n"
            f"parent_id: {parent_id}\nencryption_applied: 0\ntype_: 2"
        ).encode()
    return (
        f"{title}\n\n{body}\n\nid: {item_id}\nparent_id: {parent_id}\n"
        f"created_time: {timestamp}\nupdated_time: {timestamp}\nuser_created_time: {timestamp}\n"
        f"user_updated_time: {timestamp}\nencryption_applied: 0\nmarkup_language: 1\ntype_: 1"
    ).encode()
