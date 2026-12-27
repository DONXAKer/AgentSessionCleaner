from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .adapters.base import timestamp_ms
from .models import Candidate, Session


def sqlite_inode(value):
    # Windows file IDs can exceed SQLite's signed 64-bit integer range.
    return f"ino:{value}" if value is not None and value >= 2**63 else value


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _init_schema(self) -> None:
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS scans (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    started_at INTEGER NOT NULL,
                    finished_at INTEGER,
                    agent_errors TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS live_sessions (
                    scan_id TEXT REFERENCES scans(id) ON DELETE CASCADE,
                    id TEXT, data TEXT NOT NULL, details TEXT, PRIMARY KEY(scan_id, id)
                );
                CREATE TABLE IF NOT EXISTS scan_progress (
                    scan_id TEXT PRIMARY KEY REFERENCES scans(id) ON DELETE CASCADE,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    scan_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    title TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    created_at INTEGER,
                    updated_at INTEGER,
                    archived INTEGER NOT NULL,
                    active INTEGER NOT NULL,
                    storage_paths TEXT NOT NULL,
                    event_files TEXT NOT NULL,
                    workspace_roots TEXT NOT NULL,
                    storage_size INTEGER NOT NULL,
                    error TEXT,
                    PRIMARY KEY (scan_id, id)
                );
                CREATE TABLE IF NOT EXISTS candidates (
                    scan_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    confidence TEXT NOT NULL,
                    evidence TEXT NOT NULL,
                    exists_flag INTEGER NOT NULL,
                    is_dir INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER,
                    inode INTEGER,
                    PRIMARY KEY (scan_id, id)
                );
                CREATE TABLE IF NOT EXISTS file_event_cache (
                    path TEXT PRIMARY KEY,
                    inode INTEGER,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    byte_offset INTEGER NOT NULL,
                    line_count INTEGER NOT NULL,
                    events TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS session_filter ON sessions(scan_id,agent,cwd,updated_at);
                CREATE INDEX IF NOT EXISTS by_session ON candidates(scan_id,session_id);
                CREATE INDEX IF NOT EXISTS by_path ON candidates(scan_id,path);
                CREATE TABLE IF NOT EXISTS deletion_batches (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    preview TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deletion_items (
                    batch_id TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    item_type TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error TEXT,
                    backup_path TEXT,
                    PRIMARY KEY (batch_id, item_key)
                );
                """
            )

            db.execute("CREATE TABLE IF NOT EXISTS scan_checkpoint(id TEXT PRIMARY KEY)")
            db.execute("BEGIN IMMEDIATE")
            if "prefix_digest" not in {
                row["name"] for row in db.execute("PRAGMA table_info(file_event_cache)")
            }:
                db.execute("ALTER TABLE file_event_cache ADD COLUMN prefix_digest TEXT")

    def publish_sessions(self, scan_id, rows):
        with self._connect() as db:
            db.executemany(
                "INSERT OR REPLACE INTO live_sessions VALUES (?,?,?,?)",
                [(scan_id, row["id"], json.dumps(row), json.dumps(details)) for row, details in rows],
            )

    def live_detail(self, scan_id, uid):
        with self._connect() as db:
            row = db.execute(
                "SELECT data, details FROM live_sessions WHERE scan_id=? AND id=?", (scan_id, uid)
            ).fetchone()
        if row:
            return dict(session=json.loads(row[0]), candidates=json.loads(row[1]))

    def live_sessions(self, scan_id):
        with self._connect() as db:
            return [
                json.loads(row[0])
                for row in db.execute("SELECT data FROM live_sessions WHERE scan_id=?", (scan_id,))
            ]

    def last_complete(self):
        with self._connect() as db:
            row = db.execute(
                "SELECT id FROM scans WHERE status LIKE 'completed%' "
                "ORDER BY started_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else None

    def update_progress(self, scan_id: str, progress: dict) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO scan_progress(scan_id, data) VALUES (?, ?)",
                (scan_id, json.dumps(progress)),
            )

    def checkpoint(self):
        with self._connect() as db:
            return {r[0] for r in db.execute("SELECT id FROM scan_checkpoint")}

    def interrupt_scans(self):
        with self._connect() as db:
            db.execute("""INSERT OR IGNORE INTO scan_checkpoint
                SELECT id FROM live_sessions WHERE json_extract(data,'$.analysis')='ready'""")
            db.execute("DELETE FROM live_sessions")
            db.execute("DELETE FROM scan_progress")
            db.execute(
                "UPDATE scans SET status='interrupted',finished_at=? WHERE status='running'",
                (self._now(),),
            )

    @staticmethod
    def _now() -> int:
        return int(time.time() * 1000)

    def create_scan(self) -> str:
        scan_id = uuid.uuid4().hex
        with self._connect() as db:
            db.execute(
                "INSERT INTO scans(id, status, started_at) VALUES (?, 'running', ?)",
                (scan_id, self._now()),
            )
        return scan_id

    def finish_scan(self, scan_id: str, status: str, agent_errors: dict[str, str]) -> None:
        with self._connect() as db:
            if status.startswith("completed"):
                db.execute("DELETE FROM scan_checkpoint")
            db.execute("DELETE FROM live_sessions WHERE scan_id=?", (scan_id,))
            db.execute("DELETE FROM scan_progress WHERE scan_id=?", (scan_id,))
            db.execute(
                "UPDATE scans SET status=?, finished_at=?, agent_errors=? WHERE id=?",
                (status, self._now(), json.dumps(agent_errors), scan_id),
            )

    def get_scan(self, scan_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT scans.*, p.data AS progress FROM scans "
                "LEFT JOIN scan_progress p ON p.scan_id=scans.id WHERE scans.id=?",
                (scan_id,),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        if result["progress"]:
            result["progress"] = json.loads(result["progress"])
        else:
            del result["progress"]
        result["agent_errors"] = json.loads(result["agent_errors"])
        return result

    def latest_scan(self) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT id FROM scans ORDER BY started_at DESC,rowid DESC LIMIT 1"
            ).fetchone()
        return self.get_scan(row["id"]) if row else None

    def replace_scan_data(
        self, scan_id: str, sessions: Iterable[Session], candidates: Iterable[Candidate]
    ) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM candidates WHERE scan_id=?", (scan_id,))
            db.execute("DELETE FROM sessions WHERE scan_id=?", (scan_id,))
            for session in sessions:
                db.execute(
                    """
                    INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        scan_id,
                        session.uid,
                        session.id,
                        session.agent,
                        session.title,
                        session.cwd,
                        session.created_at,
                        session.updated_at,
                        int(session.archived),
                        int(session.active),
                        json.dumps(session.storage_paths),
                        json.dumps(session.event_files),
                        json.dumps(session.workspace_roots),
                        session.storage_size,
                        session.error,
                    ),
                )
            for candidate in candidates:
                db.execute(
                    "INSERT INTO candidates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        scan_id,
                        candidate.id,
                        candidate.session_uid,
                        candidate.path,
                        candidate.confidence,
                        json.dumps(candidate.evidence),
                        int(candidate.exists),
                        int(candidate.is_dir),
                        candidate.size,
                        candidate.mtime_ns,
                        sqlite_inode(candidate.inode),
                    ),
                )

    @staticmethod
    def _session_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        for key in ("storage_paths", "event_files", "workspace_roots"):
            result[key] = json.loads(result[key])
        # Legacy Kimi snapshots contain ISO timestamps beside integer milliseconds.
        for key in ("created_at", "updated_at"):
            if isinstance(result[key], str):
                result[key] = timestamp_ms(result[key])
        result["archived"] = bool(result["archived"])
        result["active"] = bool(result["active"])
        return result

    @staticmethod
    def _candidate_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["evidence"] = json.loads(result["evidence"])
        result["exists"] = bool(result.pop("exists_flag"))
        result["is_dir"] = bool(result["is_dir"])
        return result

    def list_sessions(self, scan_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT s.*, COUNT(c.id) AS candidate_count
                FROM sessions s LEFT JOIN candidates c
                  ON c.scan_id=s.scan_id AND c.session_id=s.id
                WHERE s.scan_id=?
                GROUP BY s.scan_id, s.id
                ORDER BY COALESCE(s.updated_at, s.created_at, 0) DESC
                """,
                (scan_id,),
            ).fetchall()
        return sorted(
            (self._session_dict(row) for row in rows),
            key=lambda s: s["updated_at"] or s["created_at"] or 0,
            reverse=True,
        )

    def get_session(self, scan_id: str, session_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM sessions WHERE scan_id=? AND id=?", (scan_id, session_id)
            ).fetchone()
        return self._session_dict(row) if row else None

    def get_sessions(self, scan_id: str, session_ids: list[str]) -> list[dict[str, Any]]:
        if not session_ids:
            return []
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM sessions WHERE scan_id=? AND id IN (SELECT value FROM json_each(?))",
                (scan_id, json.dumps(session_ids)),
            ).fetchall()
        return [self._session_dict(row) for row in rows]

    def list_candidates(self, scan_id: str, session_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM candidates WHERE scan_id=?"
        args: list[Any] = [scan_id]
        if session_id:
            query += " AND session_id=?"
            args.append(session_id)
        query += " ORDER BY path"
        with self._connect() as db:
            rows = db.execute(query, args).fetchall()
        return [self._candidate_dict(row) for row in rows]

    def get_candidates(self, scan_id: str, candidate_ids: list[str]) -> list[dict[str, Any]]:
        if not candidate_ids:
            return []
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM candidates WHERE scan_id=? AND id IN (SELECT value FROM json_each(?))",
                (scan_id, json.dumps(candidate_ids)),
            ).fetchall()
        return [self._candidate_dict(row) for row in rows]

    def get_file_events(self, path: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM file_event_cache WHERE path=?", (path,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        if isinstance(result["inode"], str) and result["inode"].startswith("ino:"):
            result["inode"] = int(result["inode"][4:])
        result["events"] = json.loads(result["events"])
        return result

    def save_file_events(
        self,
        path: str,
        inode: int | None,
        size: int,
        mtime_ns: int,
        byte_offset: int,
        line_count: int,
        events: list[dict[str, Any]],
        prefix_digest: str | None = None,
    ) -> None:
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO file_event_cache(path, inode, size, mtime_ns, byte_offset, line_count, events, prefix_digest)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                  inode=excluded.inode, size=excluded.size, mtime_ns=excluded.mtime_ns,
                  byte_offset=excluded.byte_offset, line_count=excluded.line_count, events=excluded.events, prefix_digest=excluded.prefix_digest
                """,
                (
                    path,
                    sqlite_inode(inode),
                    size,
                    mtime_ns,
                    byte_offset,
                    line_count,
                    json.dumps(events),
                    prefix_digest,
                ),
            )

    def create_preview(self, preview: dict[str, Any], ttl_seconds: int = 120) -> str:
        batch_id = uuid.uuid4().hex
        now = self._now()
        with self._connect() as db:
            db.execute(
                "INSERT INTO deletion_batches VALUES (?, 'preview', ?, ?, ?)",
                (batch_id, now, now + ttl_seconds * 1000, json.dumps(preview)),
            )
        return batch_id

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM deletion_batches WHERE id=?", (batch_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["preview"] = json.loads(result["preview"])
        return result

    def set_batch_status(self, batch_id: str, status: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE deletion_batches SET status=? WHERE id=?", (status, batch_id))

    def save_deletion_result(
        self,
        batch_id: str,
        item: dict[str, Any],
        status: str,
        error: str | None = None,
        backup_path: str | None = None,
    ) -> None:
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO deletion_items(
                    batch_id, item_key, item_type, item_id, path, status, error, backup_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(batch_id, item_key) DO UPDATE SET
                  status=excluded.status, error=excluded.error, backup_path=excluded.backup_path
                """,
                (
                    batch_id,
                    item["key"],
                    item["type"],
                    item["id"],
                    item["path"],
                    status,
                    error,
                    backup_path,
                ),
            )

    def deletion_results(self, batch_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM deletion_items WHERE batch_id=? ORDER BY item_key", (batch_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def claim(self, token: str):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = self._now()
            db.execute(
                "UPDATE deletion_batches SET status='expired' WHERE status='preview' AND expires_at<=?",
                (now,),
            )
            changed = db.execute(
                "UPDATE deletion_batches SET status='running' WHERE id=? AND status='preview' AND expires_at>?",
                (token, now),
            ).rowcount
        if not changed:
            raise ValueError("Предпросмотр истёк или уже использован")

    def incomplete_sessions(self):
        # Limit recovery to paths already recorded by an actual operation.
        with self._connect() as db:
            rows = db.execute("""
                SELECT i.item_id,i.path,i.status,b.id FROM deletion_items i
                JOIN deletion_batches b ON i.batch_id=b.id
                WHERE i.item_type='session' AND b.status IN ('completed','partial','failed')
                ORDER BY b.created_at DESC,b.rowid DESC,i.item_key""").fetchall()
        latest = {}
        for uid, path, status, batch in rows:
            current, entries = latest.setdefault(uid, (batch, []))
            if current == batch:
                entries.append((path, status))
        for uid, (_, entries) in latest.items():
            if entries[0][1] == "success" and any(
                status in ("error", "blocked") for _, status in entries[1:]
            ):
                yield uid, entries

    def history(self, limit=100):
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    """
                SELECT id, status, created_at, json_extract(preview,'$.mode') AS mode,
                json_extract(preview,'$.total_size') AS total_size
                FROM deletion_batches WHERE status NOT IN ('expired','preview')
                ORDER BY created_at DESC LIMIT ?""",
                    (limit,),
                )
            ]

    def settings(self):
        with self._connect() as db:
            return {k: json.loads(v) for k, v in db.execute("SELECT key,value FROM settings")}

    def configure(self, changes):
        with self._connect() as db:
            db.executemany(
                "INSERT OR REPLACE INTO settings VALUES (?,?)",
                [(k, json.dumps(v)) for k, v in changes.items()],
            )

    def maintain(self):
        count = self.settings().get("retain", 5)
        with self._connect() as db:
            db.execute(
                "UPDATE deletion_batches SET status='expired' WHERE status='preview' AND expires_at<=?",
                (self._now(),),
            )
            stale = """SELECT id FROM scans WHERE status LIKE 'completed%' AND id NOT IN
                    (SELECT id FROM scans WHERE status LIKE 'completed%' ORDER BY started_at DESC,rowid DESC LIMIT ?)
                    AND id NOT IN (SELECT json_extract(preview,'$.scan_id') FROM deletion_batches
                    WHERE status IN ('preview','running'))"""
            for table, field in (("candidates", "scan_id"), ("sessions", "scan_id"), ("scans", "id")):
                db.execute(f"DELETE FROM {table} WHERE {field} IN ({stale})", (count,))
            for (p,) in db.execute("SELECT path FROM file_event_cache").fetchall():
                try:
                    Path(p).stat()
                except FileNotFoundError:
                    db.execute("DELETE FROM file_event_cache WHERE path=?", (p,))
                except OSError:
                    pass

    def cache(self, action="stats"):
        with self._connect() as db:
            if action == "clear":
                db.execute("DELETE FROM file_event_cache")
            elif action == "compact":
                db.execute("VACUUM")
            row = db.execute(
                "SELECT count(*),coalesce(sum(length(cast(events as blob))),0) FROM file_event_cache"
            ).fetchone()
            return dict(
                files=row[0],
                bytes=row[1],
                database=str(self.path),
                database_bytes=self.path.stat().st_size,
            )

    def folder_rows(self, scan_id):
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    """
                SELECT id, session_id, path, confidence, exists_flag AS "exists", is_dir, size
                FROM candidates WHERE scan_id=? ORDER BY path""",
                    (scan_id,),
                )
            ]

    def links(self, scan_id):
        with self._connect() as db:
            return db.execute(
                "SELECT path,session_id FROM candidates WHERE scan_id=?", (scan_id,)
            ).fetchall()
