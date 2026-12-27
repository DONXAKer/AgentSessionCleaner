from __future__ import annotations

import json
import os
import shutil
import tempfile
from itertools import chain
from pathlib import Path
from typing import Any

from ..locks import file_lock
from ..models import Session
from .base import (
    Adapter,
    file_mtime_ms,
    is_process_active,
    paths_size,
    recently_written,
    timestamp_ms,
)


class CodexAdapter(Adapter):
    name = "codex"

    def __init__(self, root: Path | None = None):
        super().__init__(root or Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")))

    def _index(self) -> dict[str, dict[str, Any]]:
        result = {}
        path = self.root / "session_index.jsonl"
        for _, record in self.jsonl_records(path):
            session_id = record.get("id") or record.get("session_id") or record.get("thread_id")
            if session_id:
                result[str(session_id)] = record
        return result

    def discover(self, process_output: set[str], *, on_found=None) -> list[Session]:
        sessions_root = self.root / "sessions"
        archive = self.root / "archived_sessions"
        index = self._index()
        sessions = []
        for path in chain(sessions_root.rglob("rollout-*.jsonl"), archive.rglob("rollout-*.jsonl")):
            metadata: dict[str, Any] = {}
            for _, record in self.jsonl_records(path, limit=20):
                if record.get("type") == "session_meta":
                    metadata = record.get("payload") or {}
                    if not isinstance(metadata, dict):
                        metadata = {}
                    break
            session_id = str(
                metadata.get("id") or metadata.get("session_id") or path.stem.split("-")[-1]
            )
            index_entry = index.get(session_id, {})
            cwd = str(metadata.get("cwd") or index_entry.get("cwd") or "")
            roots = metadata.get("runtime_workspace_roots") or ([cwd] if cwd else [])
            if not isinstance(roots, list):
                roots = [cwd] if cwd else []
            title = (
                index_entry.get("thread_name")
                or index_entry.get("title")
                or index_entry.get("name")
                or metadata.get("title")
            )
            title = title or (f"{Path(cwd).name} · {session_id[:8]}" if cwd else session_id)
            attachments = self.root / "attachments" / session_id
            storage = [str(path)] + (
                [str(attachments)]
                if session_id not in (".", "..")
                and Path(session_id).name == session_id
                and attachments.is_dir()
                else []
            )
            created = timestamp_ms(metadata.get("timestamp")) or file_mtime_ms(path)
            updated = timestamp_ms(index_entry.get("updated_at")) or file_mtime_ms(path)
            error = None if metadata else "В первых записях не найден session_meta"
            sessions.append(
                Session(
                    agent=self.name,
                    id=session_id,
                    archived=path.is_relative_to(archive),
                    title=title,
                    cwd=cwd,
                    created_at=created,
                    updated_at=updated,
                    active=is_process_active(session_id, process_output)
                    or recently_written([str(path)]),
                    storage_paths=storage,
                    event_files=[str(path)],
                    workspace_roots=[str(item) for item in roots],
                    storage_size=0 if on_found else paths_size(storage),
                    error=error,
                )
            )
            if on_found:
                on_found(sessions[-1])
        return sessions

    def update_index(self, session: dict[str, Any], backup_dir: Path) -> str | None:
        return self.update_indexes([session], backup_dir)

    def update_indexes(self, sessions, backup_dir):
        ids = {session["session_id"] for session in sessions}
        index_path = self.root / "session_index.jsonl"
        with file_lock(self.root / ".asc-session-index.lock"):
            if not index_path.exists():
                return None
            return self._rewrite_index(index_path, ids, backup_dir)

    @staticmethod
    def _rewrite_index(index_path, ids, backup_dir):
        if index_path.is_symlink() or not index_path.is_file():
            raise ValueError("Недопустимый индекс или ID")
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / "session_index.jsonl"
        with index_path.open("rb") as source:
            before = os.fstat(source.fileno())
            original = source.read()
        # Keep a hard link to the original inode so an already-open writer
        # can still be recovered. Fall back to a snapshot across volumes.
        try:
            os.link(index_path, backup)
        except FileExistsError:
            raise
        except OSError:
            with backup.open("xb") as target:
                target.write(original)
        with tempfile.TemporaryDirectory(dir=index_path.parent, prefix=".asc-index-") as work:
            updated = Path(work) / "updated"
            previous = index_path.with_name(Path(work).name + ".previous")
            with updated.open("xb") as target:
                for line in original.splitlines(keepends=True):
                    try:
                        record = json.loads(line)
                    except (ValueError, UnicodeError):
                        record = None
                    if isinstance(record, dict):
                        rid = record.get("id") or record.get("session_id") or record.get("thread_id")
                        if isinstance(rid, str) and rid in ids:
                            continue
                    target.write(line)
                target.flush()
                os.fsync(target.fileno())
            shutil.copymode(index_path, updated)
            # Fail before touching the live index on filesystems without links.
            probe = Path(work) / "link-test"
            os.link(updated, probe)
            probe.unlink()
            # Other cleaner instances hold the same lock. For external writers,
            # capture the actual version and publish only to a still-free name.
            os.rename(index_path, previous)
            try:
                if (
                    previous.is_symlink()
                    or not os.path.samestat(before, previous.stat())
                    or previous.read_bytes() != original
                ):
                    raise ValueError("Индекс изменился во время очистки")
                os.link(updated, index_path)
            except Exception:
                try:
                    os.link(previous, index_path, follow_symlinks=False)
                    previous.unlink()
                except OSError:
                    conflict = index_path.with_name(".asc-conflict-" + Path(work).name)
                    os.rename(previous, conflict)
                    raise ValueError(
                        f"Конфликт индекса. Предыдущая версия сохранена в {conflict}"
                    ) from None
                raise
            else:
                if previous.read_bytes() != original:
                    raise ValueError(f"Внешняя запись в индекс. Изменённый файл сохранён в {previous}")
                previous.unlink()
        return str(backup)

    def owns(self, session, path):
        root = self.root.resolve()
        sid = session["session_id"]
        return (
            path == root / "attachments" / sid
            and path.is_dir()
            or path.is_file()
            and path.match("rollout-*.jsonl")
            and path.relative_to(root).parts[0] in ("sessions", "archived_sessions")
        )
