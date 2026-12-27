from __future__ import annotations

import json
import os
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from ..models import Session
from ..system import linked
from ..system import process_session_ids as process_session_ids


def timestamp_ms(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value * 1000 if value < 10_000_000_000 else value)
    if isinstance(value, str):
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    return None


def file_mtime_ms(path: Path) -> int | None:
    try:
        return int(path.stat().st_mtime * 1000)
    except OSError:
        return None


def path_size(path: Path, on_error=None) -> int:
    try:
        if linked(path.lstat()) or path.is_file():
            return path.lstat().st_size
        total = 0
        for root, dirs, files in os.walk(path, followlinks=False, onerror=on_error):
            dirs[:] = [name for name in dirs if not linked((Path(root) / name).lstat())]
            for name in files:
                item = Path(root) / name
                try:
                    total += item.lstat().st_size
                except OSError as exc:
                    if on_error:
                        on_error(exc)
        return total
    except OSError as exc:
        if on_error:
            on_error(exc)
        return 0


def paths_size(paths: list[str], on_error=None) -> int:
    return sum(path_size(Path(path), on_error) for path in paths)


def recently_written(paths: list[str], seconds: int = 120) -> bool:
    threshold = time.time() - seconds
    for value in paths:
        try:
            if Path(value).stat().st_mtime >= threshold:
                return True
        except OSError:
            pass
    return False


def is_process_active(session_id: str, process_output: set[str]) -> bool:
    return any(session_id in output for output in process_output)


class Adapter(ABC):
    read_only = False
    name: str

    def __init__(self, root: Path):
        self.root = root.expanduser().absolute()

    @abstractmethod
    def discover(self, process_output: set[str], *, on_found=None) -> list[Session]:
        raise NotImplementedError

    def update_index(self, session: dict[str, Any], backup_dir: Path) -> str | None:
        return None

    def update_indexes(self, sessions, backup_dir):
        for session in sessions:
            self.update_index(session, backup_dir)
        return None

    @staticmethod
    def jsonl_records(
        path: Path, start: int = 0, limit: int | None = None
    ) -> Iterator[tuple[int, dict[str, Any]]]:
        count = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as source:
                for line_number, line in enumerate(source, 1):
                    if line_number < start:
                        continue
                    if limit is not None and count >= limit:
                        break
                    count += 1
                    try:
                        value = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(value, dict):
                        yield line_number, value
        except OSError:
            return

    def owns(self, session, path):
        return False
