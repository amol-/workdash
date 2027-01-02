"""Joplin sync projection of repository analyses and notes."""

import hashlib
import json
import os
import re
import time
from contextlib import suppress
from datetime import UTC, datetime
from email.utils import formatdate
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree as ET

from ...data_tree import analysis_kind, repo_data_dir


def serve_webdav(
    environ,
    start_response,
    data_root: Path,
    dashboard_repositories: frozenset[str],
    sync_state: dict,
):
    method = environ["REQUEST_METHOD"]
    path = environ.get("PATH_INFO", "").removeprefix("/webdav").strip("/")
    try:
        entries, writable, note_paths = _sync_projection(
            data_root,
            dashboard_repositories,
            sync_state,
            method,
            path,
            environ.get("HTTP_DEPTH", "infinity"),
        )
    except (OSError, UnicodeError):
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
        status = _write_joplin_item(environ, method, path, entries, writable, note_paths)
    elif method == "DELETE":
        status = "204 No Content" if path in entries else "404 Not Found"
    elif method in ("PUT", "MKCOL"):
        status = "204 No Content"
    else:
        status = "404 Not Found"
    if method in ("PUT", "DELETE", "MKCOL") and status.startswith(("201", "204")):
        sync_state.pop("items", None)
    headers.append(("Content-Length", str(len(content))))
    start_response(status, headers)
    return [b"" if method == "HEAD" else content]


def _sync_projection(data_root, dashboard_repositories, sync_state, method, path, depth):
    cached_repositories, cached_items = sync_state.get("items", (None, {}))
    if dashboard_repositories != cached_repositories:
        cached_items = {}
    cached = cached_items.get(path)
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
        entries, writable, note_paths, sources, dashboard_folders = _project_knowledge(
            data_root,
            dashboard_repositories,
            path if method in ("GET", "HEAD", "PROPFIND") else None,
            method == "PROPFIND" and depth != "0",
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
            # Joplin compares listing timestamps, including for backdated edits.
            if any(
                name not in changes or changes[name][0] != digest
                for name, digest in fingerprints.items()
            ):
                sync_state["clock"] = max(
                    time.time_ns() // 1_000_000, sync_state.get("clock", 0) + 1
                )
            for name, digest in fingerprints.items():
                source, metadata = sources.get(name, (None, None))
                stat = source.stat() if source else None
                if name not in changes or changes[name][0] != digest:
                    if stat:
                        changed_at = stat.st_ctime_ns // 1_000_000
                    elif name in changes or name in dashboard_folders:
                        # Empty notebooks have no disk timestamp for incremental sync.
                        changed_at = sync_state["clock"]
                    else:
                        changed_at = int(entries[name][1] * 1000)
                    if name in changes:
                        changed_at = max(changed_at, changes[name][1] + 1)
                    changes[name] = (digest, changed_at)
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
                sync_state["changes"] = {name: changes[name] for name in fingerprints}
            else:
                cached_items.pop(path, None)
                cached_items.update(items)
                items = cached_items
            sync_state["items"] = (dashboard_repositories, items)
    return entries, writable, note_paths


def _file_signature(path):
    if path.is_symlink():
        return None
    with suppress(OSError):
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size
    return None


def _write_direct(environ, method, path, writable):
    parts = path.split("/")
    repo, dashboard_seed = None, False
    if len(parts) >= 3 and parts[1] in ("notes", "memory"):
        repo, dashboard_seed = next(
            (
                (directory, dashboard_seed)
                for directory, _origin_prefix, dashboard_seed in writable.values()
                if directory.name == parts[1]
                and directory.parent.name == parts[0].partition("__")[2]
                and directory.parent.parent.name == parts[0].partition("__")[0]
            ),
            (None, False),
        )
    if repo is None:
        # Writes with no writable destination are acknowledged and ignored so
        # sync clients continue past read-only paths instead of aborting.
        return "204 No Content"
    destination = None
    if all(part not in ("", ".", "..") for part in parts[2:]):
        candidate = repo.joinpath(*parts[2:])
        if (
            (candidate.parent.is_dir() or candidate.parent == repo)
            and candidate.resolve().is_relative_to(repo.resolve())
            and not any(p.is_symlink() for p in (candidate, *candidate.parents) if p != repo.parent)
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
            body = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
            destination.parent.mkdir(parents=True, exist_ok=True)
            if dashboard_seed and not exists and _has_directory_alias(repo.parent):
                raise ValueError("Invalid repository spelling")
            destination.write_bytes(body)
            status = "204 No Content" if exists else "201 Created"
    except (ValueError, OSError):
        status = "403 Forbidden"
    return status


def _write_joplin_item(environ, method, path, entries, writable, note_paths):
    if path in entries and path not in note_paths:
        # Read-only projection items are acknowledged and ignored so sync continues.
        return "204 No Content"
    try:
        if method == "DELETE":
            note_paths[path].unlink()
            return "204 No Content"
        data = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0)).decode("utf-8")
        text, metadata = data.rsplit("\n\n", 1)
        title, _, body = text.partition("\n\n")
        fields = dict(line.split(": ", 1) for line in metadata.splitlines() if ": " in line)
        if "parent_id" not in fields:
            raise ValueError("Missing parent")
        if fields["parent_id"] not in writable:
            # Creates into read-only or unknown notebooks are acknowledged and ignored.
            return "204 No Content"
        root, origin_prefix, dashboard_seed = writable[fields["parent_id"]]
        if (
            fields.get("type_") != "1"
            or fields.get("id") != path[:-3]
            or fields.get("encryption_applied", "0") != "0"
            or fields.get("markup_language", "1") != "1"
            or fields.get("is_todo", "0") != "0"
        ):
            raise ValueError("Not a note")
        if path in note_paths and not note_paths[path].is_relative_to(root):
            raise ValueError("Cannot move note")
        # The origin hash keys the note logically, never by its filesystem path.
        origin = hashlib.md5(
            f"{origin_prefix}:{path}".encode(),
            usedforsecurity=False,
        ).hexdigest()
        destination = note_paths.get(path, root / f"{path[:-3]}--{origin}.md")
        if destination.is_symlink() or not destination.resolve().is_relative_to(root.resolve()):
            raise ValueError("Invalid note path")
        if fields.get("deleted_time", "0") != "0":
            if path in note_paths:
                destination.unlink()
            return "204 No Content"
        body = f"<!-- workdash-title: {json.dumps(title)} -->\n{body}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        if dashboard_seed and path not in note_paths and _has_directory_alias(root.parent):
            raise ValueError("Invalid repository spelling")
        destination.write_text(body, encoding="utf-8")
        status = "204 No Content" if path in note_paths else "201 Created"
    except (ValueError, UnicodeError, OSError):
        status = "403 Forbidden"
    return status


def _project_knowledge(
    data_root: Path, dashboard_repositories: frozenset[str], requested: str | None, listing: bool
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
    notebooks = {}
    note_paths = {}
    sources = {}
    for repo, owner, name, kind, number, analysis, metadata, modified in _discover_analyses(
        data_root
    ):
        notebook_id = hashlib.md5(f"repo:{repo}".encode(), usedforsecurity=False).hexdigest()
        notebooks[notebook_id] = repo
        note_id = hashlib.md5(
            f"analysis:{repo}:{kind}:{number}".encode(), usedforsecurity=False
        ).hexdigest()
        folder_name = f"{notebook_id}.md"
        folder_mtime = max(modified, entries.get(folder_name, (None, 0))[1])
        entries[folder_name] = (
            _serialize_item(f"{owner}__{name}", notebook_id, root_id, folder_mtime),
            folder_mtime,
        )
        parent_id = hashlib.md5(f"analyses:{repo}".encode(), usedforsecurity=False).hexdigest()
        item_name = f"{note_id}.md"
        sources[item_name] = (analysis, metadata)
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
        virtual_repo = f"{owner}__{name}"
        entries[virtual_repo] = (None, modified)
        entries[f"{virtual_repo}/analyses"] = (None, modified)
        virtual_analysis = f"{virtual_repo}/analyses/{kind}-{number}.md"
        with suppress(OSError):
            entries[virtual_analysis] = (
                analysis.read_bytes() if needed(virtual_analysis) else b"",
                modified,
            )

    for owner_dir, repo_dir in _discover_note_repositories(data_root):
        repo = f"{owner_dir.name}/{repo_dir.name}"
        notebook_id = hashlib.md5(f"repo:{repo}".encode(), usedforsecurity=False).hexdigest()
        notebooks[notebook_id] = repo
        folder_name = f"{notebook_id}.md"
        modified = max((repo_dir / "notes").stat().st_mtime, entries.get(folder_name, (None, 0))[1])
        entries[folder_name] = (
            _serialize_item(f"{owner_dir.name}__{repo_dir.name}", notebook_id, root_id, modified),
            modified,
        )

    dashboard_only = dashboard_repositories.difference(notebooks.values())
    for repo in sorted(dashboard_only):
        # A first write through a directory alias would be discovered under a different notebook ID.
        if _has_directory_alias(repo_data_dir(data_root, repo)):
            continue
        notebook_id = hashlib.md5(f"repo:{repo}".encode(), usedforsecurity=False).hexdigest()
        notebooks[notebook_id] = repo
        entries[f"{notebook_id}.md"] = (
            _serialize_item(repo.replace("/", "__"), notebook_id, root_id, 0),
            0,
        )
    writable, dashboard_folders = _project_notebooks(
        data_root, notebooks, entries, note_paths, needed, sources, dashboard_only
    )

    return entries, writable, note_paths, sources, dashboard_folders


def _has_directory_alias(repo_dir: Path) -> bool:
    for directory in (repo_dir.parent, repo_dir):
        if directory.is_symlink() or not directory.is_dir():
            break
        if not any(entry.name == directory.name for entry in directory.parent.iterdir()):
            return True
    return False


def _project_notebooks(data_root, notebooks, entries, note_paths, needed, sources, dashboard_only):
    writable = {}
    dashboard_folders = set()
    for notebook_id, repo in notebooks.items():
        virtual_repo = repo.replace("/", "__")
        entries[virtual_repo] = (None, entries[f"{notebook_id}.md"][1])
        repo_dir = repo_data_dir(data_root, repo)
        safe_repo = not (repo_dir.parent.is_symlink() or repo_dir.is_symlink())
        dashboard_seed = repo in dashboard_only
        categories = ("notes",) if dashboard_seed else ("analyses", "notes", "memory")
        for category in categories:
            category_dir = repo_dir / category
            safe_category = safe_repo and not category_dir.is_symlink()
            exists = safe_category and category_dir.is_dir()
            if category == "memory" and not exists:
                continue
            child_id = hashlib.md5(f"{category}:{repo}".encode(), usedforsecurity=False).hexdigest()
            if dashboard_seed:
                dashboard_folders.update((f"{notebook_id}.md", f"{child_id}.md"))
            modified = entries[f"{notebook_id}.md"][1]
            if exists:
                modified = max(modified, category_dir.stat().st_mtime)
            entries[f"{child_id}.md"] = (
                _serialize_item(category, child_id, notebook_id, modified),
                modified,
            )
            entries[f"{virtual_repo}/{category}"] = (None, modified)
            if category == "analyses" or not safe_category:
                continue
            writable[child_id] = (category_dir, f"{category}/{repo}", dashboard_seed)
            if not exists:
                continue
            for note_path, modified, is_directory in _discover_notes(category_dir):
                if is_directory:
                    entries[
                        f"{virtual_repo}/{category}/{note_path.relative_to(category_dir).as_posix()}"
                    ] = (None, modified)
                    continue
                virtual_name = (
                    f"{virtual_repo}/{category}/{note_path.relative_to(category_dir).as_posix()}"
                )
                with suppress(OSError):
                    entries[virtual_name] = (
                        note_path.read_bytes() if needed(virtual_name) else b"",
                        modified,
                    )
                if note_path.suffix != ".md":
                    continue
                relative = note_path.relative_to(category_dir)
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
                sources[item_path] = (note_path, None)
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

    return writable, dashboard_folders


def _discover_analyses(data_root: Path):
    for owner_dir in sorted(data_root.iterdir()) if data_root.is_dir() else ():
        if owner_dir.is_symlink() or not owner_dir.is_dir():
            continue
        for repo_dir in sorted(owner_dir.iterdir()):
            if repo_dir.is_symlink() or not repo_dir.is_dir():
                continue
            analyses = repo_dir / "analyses"
            if analyses.is_symlink() or not analyses.is_dir():
                continue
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
                    kind = analysis_kind(item["item_type"])
                    if not owner or not name or type(number) is not int or number < 1:
                        continue
                    if metadata.name != f"{kind}-{number}.json":
                        continue
                    analysis = analyses / f"{kind}-{number}.md"
                    if analysis.is_symlink() or not analysis.is_file():
                        continue
                    modified = analysis.stat().st_mtime
                except (ValueError, KeyError, TypeError, UnicodeError):
                    continue
                yield repo, owner, name, kind, number, analysis, metadata, modified


def _discover_note_repositories(data_root: Path):
    """Yield the ``(owner_dir, repo_dir)`` pairs that hold a notes directory."""

    for owner_dir in sorted(data_root.iterdir()) if data_root.is_dir() else ():
        if owner_dir.is_symlink() or not owner_dir.is_dir():
            continue
        for repo_dir in sorted(owner_dir.iterdir()):
            if repo_dir.is_symlink() or not repo_dir.is_dir():
                continue
            notes = repo_dir / "notes"
            if notes.is_symlink() or not notes.is_dir():
                continue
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
