from __future__ import annotations

import json
import os
from pathlib import Path

from ..models import Session
from .base import (
    Adapter,
    file_mtime_ms,
    is_process_active,
    paths_size,
    recently_written,
    timestamp_ms,
)


class KimiAdapter(Adapter):
    name = "kimi"

    def __init__(self, root: Path | None = None):
        super().__init__(root or Path(os.environ.get("KIMI_CODE_HOME", Path.home() / ".kimi-code")))

    def discover(self, process_output: set[str], *, on_found=None) -> list[Session]:
        sessions_root = self.root / "sessions"
        if not sessions_root.is_dir():
            return []
        sessions = []
        for state_path in sessions_root.glob("wd_*/session_*/state.json"):
            session_dir = state_path.parent
            session_id = session_dir.name
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
                session_id = str(state.get("id") or session_id)
                cwd = state.get("cwd", "")
                title = state.get("title") or session_id
                created_at = timestamp_ms(state.get("createdAt")) or file_mtime_ms(state_path)
                updated_at = timestamp_ms(state.get("updatedAt")) or file_mtime_ms(state_path)
                archived = bool(state.get("archived", False))
                error = None
            except (OSError, json.JSONDecodeError) as exc:
                cwd = ""
                title = session_id
                created_at = updated_at = file_mtime_ms(state_path)
                archived = False
                error = f"Не удалось прочитать state.json: {exc}"
            event_files = [str(path) for path in sorted(session_dir.glob("agents/*/wire.jsonl"))]
            presence = (
                [str(path) for path in (session_dir / "presence").glob("*")]
                if (session_dir / "presence").is_dir()
                else []
            )
            active = (
                is_process_active(session_id, process_output)
                or recently_written(presence)
                or recently_written([*event_files, str(state_path)])
            )
            sessions.append(
                Session(
                    agent=self.name,
                    id=session_id,
                    title=title,
                    cwd=cwd,
                    created_at=created_at,
                    updated_at=updated_at,
                    archived=archived,
                    active=active,
                    storage_paths=[str(session_dir)],
                    event_files=event_files,
                    workspace_roots=[cwd] if cwd else [],
                    storage_size=0 if on_found else paths_size([str(session_dir)]),
                    error=error,
                )
            )
            if on_found:
                on_found(sessions[-1])
        return sessions

    def owns(self, session, path):
        parts = path.relative_to(self.root.resolve()).parts
        return (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[1].startswith("wd_")
            and parts[2].startswith("session_")
        )
