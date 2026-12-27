from __future__ import annotations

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


class ClaudeAdapter(Adapter):
    name = "claude"

    def __init__(self, root: Path | None = None):
        super().__init__(root or Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")))

    def discover(self, process_output: set[str], *, on_found=None) -> list[Session]:
        projects = self.root / "projects"
        if not projects.is_dir():
            return []
        sessions = []
        for path in projects.glob("*/*.jsonl"):
            metadata: dict[str, Any] = {}
            for _, record in self.jsonl_records(path, limit=100):
                for key in ("cwd", "sessionId", "session_id", "timestamp"):
                    if key in record and key not in metadata:
                        metadata[key] = record[key]
                if record.get("type") in {"summary", "ai-title"} and record.get("summary"):
                    metadata["title"] = record["summary"]
                if record.get("title"):
                    metadata["title"] = record["title"]
            session_id = str(metadata.get("sessionId") or metadata.get("session_id") or path.stem)
            cwd = str(metadata.get("cwd") or "")
            title = metadata.get("title") or (
                f"{Path(cwd).name} · {session_id[:8]}" if cwd else session_id
            )
            related = path.with_suffix("")
            storage = [str(path)] + ([str(related)] if related.is_dir() else [])
            sessions.append(
                Session(
                    agent=self.name,
                    id=session_id,
                    title=title,
                    cwd=cwd,
                    created_at=timestamp_ms(metadata.get("timestamp")) or file_mtime_ms(path),
                    updated_at=file_mtime_ms(path),
                    active=is_process_active(session_id, process_output)
                    or recently_written([str(path)]),
                    storage_paths=storage,
                    event_files=[str(path), *(str(p) for p in related.glob("subagents/*.jsonl"))],
                    workspace_roots=[cwd] if cwd else [],
                    storage_size=0 if on_found else paths_size(storage),
                    error=None if cwd else "В первых записях не найден cwd",
                )
            )
            if on_found:
                on_found(sessions[-1])
        return sessions

    def owns(self, session, path):
        parts = path.relative_to(self.root.resolve()).parts
        return (
            len(parts) == 3
            and parts[0] == "projects"
            and path.name in (session["session_id"], session["session_id"] + ".jsonl")
        )
