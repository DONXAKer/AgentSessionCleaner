from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Session:
    agent: str
    id: str
    title: str
    cwd: str
    created_at: int | None = None
    updated_at: int | None = None
    archived: bool = False
    active: bool = False
    storage_paths: list[str] = field(default_factory=list)
    event_files: list[str] = field(default_factory=list)
    workspace_roots: list[str] = field(default_factory=list)
    storage_size: int = 0
    error: str | None = None

    def size_warning(self, exc):
        if "Неполный размер" not in (self.error or ""):
            self.error = ((self.error or "") + f"\nНеполный размер: {exc}").strip()

    @property
    def uid(self) -> str:
        return f"{self.agent}:{self.id}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.uid,
            "session_id": self.id,
            "agent": self.agent,
            "title": self.title,
            "cwd": self.cwd,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "archived": self.archived,
            "active": self.active,
            "storage_paths": self.storage_paths,
            "event_files": self.event_files,
            "workspace_roots": self.workspace_roots,
            "storage_size": self.storage_size,
            "error": self.error,
        }


@dataclass
class Candidate:
    session_uid: str
    path: str
    confidence: str
    evidence: list[dict[str, Any]] = field(default_factory=list)
    exists: bool = False
    is_dir: bool = False
    size: int = 0
    mtime_ns: int | None = None
    inode: int | None = None

    @property
    def id(self) -> str:
        import hashlib

        value = f"{self.session_uid}\0{self.path}".encode()
        return hashlib.sha256(value).hexdigest()[:24]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_uid,
            "path": self.path,
            "confidence": self.confidence,
            "evidence": self.evidence,
            "exists": self.exists,
            "is_dir": self.is_dir,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "inode": self.inode,
        }
