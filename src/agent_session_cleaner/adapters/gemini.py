from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from ..models import Session
from .base import (
    Adapter,
    file_mtime_ms,
    is_process_active,
    paths_size,
    recently_written,
    timestamp_ms,
)


class GeminiAdapter(Adapter):
    name = "gemini"

    def __init__(self, root: Path | None = None):
        super().__init__(root or Path(os.environ.get("GEMINI_CLI_HOME", Path.home() / ".gemini")))

    @staticmethod
    def _metadata(path: Path) -> dict[str, Any]:
        if path.suffix == ".jsonl":
            for _, record in Adapter.jsonl_records(path, limit=20):
                if any(key in record for key in ("sessionId", "session_id", "cwd", "projectRoot")):
                    return record
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _related(project_dir: Path, session_id: str) -> list[str]:
        related = []
        for name in ("plans", "task-trackers", "tasks", "tool-outputs", "activity-logs", "logs"):
            directory = project_dir / name
            if directory.is_dir():
                related.extend(str(path) for path in directory.iterdir() if session_id == path.stem)
        return related

    def discover(self, process_output: set[str], *, on_found=None) -> list[Session]:
        tmp = self.root / "tmp"
        if not tmp.is_dir():
            return []
        sessions = []
        for path in tmp.glob("*/chats/session-*.json*"):
            metadata = self._metadata(path)
            session_id = str(
                metadata.get("sessionId")
                or metadata.get("session_id")
                or metadata.get("id")
                or path.stem
            )
            cwd = str(
                metadata.get("cwd") or metadata.get("projectRoot") or metadata.get("project_root") or ""
            )
            title = metadata.get("title") or metadata.get("summary") or metadata.get("name")
            title = title or (f"{Path(cwd).name} · {session_id[:8]}" if cwd else session_id)
            storage = [str(path)] + self._related(path.parent.parent, session_id)
            sessions.append(
                Session(
                    agent=self.name,
                    id=session_id,
                    title=title,
                    cwd=cwd,
                    created_at=timestamp_ms(
                        metadata.get("startTime")
                        or metadata.get("createdAt")
                        or metadata.get("timestamp")
                    )
                    or file_mtime_ms(path),
                    updated_at=timestamp_ms(metadata.get("lastUpdated") or metadata.get("updatedAt"))
                    or file_mtime_ms(path),
                    active=is_process_active(session_id, process_output)
                    or recently_written([str(path)]),
                    storage_paths=storage,
                    event_files=[str(path)],
                    workspace_roots=[cwd] if cwd else [],
                    storage_size=0 if on_found else paths_size(storage),
                    error=None if metadata else "Не удалось прочитать метаданные сессии",
                )
            )
            if on_found:
                on_found(sessions[-1])
        return sessions

    def owns(self, session, path):
        parts = path.relative_to(self.root.resolve()).parts
        return (
            len(parts) == 4
            and parts[0] == "tmp"
            and (
                (
                    parts[2] == "chats"
                    and path.name.startswith("session-")
                    and path.suffix in (".json", ".jsonl")
                )
                or (
                    parts[2]
                    in ("plans", "task-trackers", "tasks", "tool-outputs", "activity-logs", "logs")
                    and path.stem == session["session_id"]
                )
            )
        )
