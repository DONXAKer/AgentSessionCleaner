"""Read-only inventory. Shared databases are never session deletion targets."""

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from ..models import Session
from .base import (
    Adapter,
    file_mtime_ms,
    is_process_active,
    path_size,
    recently_written,
    timestamp_ms,
)

HOME = Path.home()
DATA = Path(os.getenv("XDG_DATA_HOME", HOME / ".local/share"))
VSCODE = (
    Path(os.getenv("APPDATA", HOME / "AppData/Roaming"))
    if os.name == "nt"
    else HOME / "Library/Application Support"
    if sys.platform == "darwin"
    else HOME / ".config"
) / "Code/User/globalStorage"

# root, layout, path to the session id relative to the file
FILES = {
    "qwen": (HOME / ".qwen", "projects/*/chats/*.jsonl", 0),
    "copilot": (Path(os.getenv("COPILOT_HOME", HOME / ".copilot")), "session-state/*/events.jsonl", 1),
    "cursor": (HOME / ".cursor", "chats/*/*/store.db", 1),
    "aider": (Path.cwd(), ".aider.chat.history.md", 0),
    "cline": (VSCODE / "saoudrizwan.claude-dev", "tasks/*/api_conversation_history.json", 1),
    "roo": (VSCODE / "rooveterinaryinc.roo-cline", "tasks/*/api_conversation_history.json", 1),
    "windsurf": (HOME / ".codeium/windsurf", "cascade/*.pb", 0),
}
DATABASES = {
    "opencode": (DATA / "opencode", "opencode.db", "session"),
    "goose": (DATA / "goose", "sessions/sessions.db", "sessions"),
}


class Catalog(Adapter):
    read_only = True

    def __init__(self, name, root=None):
        self.name = name
        super().__init__(root or (FILES | DATABASES)[name][0])

    def discover(self, process_output, *, on_found=None):
        if self.name in DATABASES:
            return self._database(process_output, on_found)
        _, pattern, parent = FILES[self.name]
        result = []
        for path in sorted(self.root.glob(pattern)):
            if not path.is_file() or path.is_symlink():
                continue
            sid = path.parent.name if parent else path.stem
            cwd = str(self.root) if self.name == "aider" else ""
            if self.name == "aider":
                sid = str(path)
            if path.suffix == ".jsonl":
                for _, row in self.jsonl_records(path, limit=20):
                    data = row.get("data") or row
                    if not isinstance(data, dict):
                        continue
                    context = data.get("context") or data
                    if isinstance(context, dict) and context.get("cwd"):
                        cwd = str(context["cwd"])
                        break
            result.append(
                Session(
                    self.name,
                    sid,
                    f"{Path(cwd).name or self.name} · {path.stem if not parent else sid}",
                    cwd,
                    None,
                    file_mtime_ms(path),
                    active=recently_written([str(path)]) or is_process_active(sid, process_output),
                    storage_paths=[str(path)],
                    storage_size=path_size(path),
                    workspace_roots=[cwd] if cwd else [],
                    event_files=[str(path)] if path.suffix == ".jsonl" else [],
                )
            )
            if on_found:
                on_found(result[-1])
        return result

    def _database(self, processes, on_found):
        _, filename, table = DATABASES[self.name]
        path = self.root / filename
        if not path.is_file():
            return []
        result = []
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                d = dict(row)
                sid = str(d["id"])
                cwd = str(d.get("directory") or d.get("working_dir") or "")
                result.append(
                    Session(
                        self.name,
                        sid,
                        d.get("title") or d.get("name") or d.get("description") or sid,
                        cwd,
                        timestamp_ms(d.get("time_created") or d.get("created_at")),
                        timestamp_ms(d.get("time_updated") or d.get("updated_at")),
                        active=is_process_active(sid, processes),
                        archived=bool(d.get("time_archived")),
                        storage_paths=[str(path)],
                        workspace_roots=[cwd] if cwd else [],
                    )
                )
                if on_found:
                    on_found(result[-1])
        return result
