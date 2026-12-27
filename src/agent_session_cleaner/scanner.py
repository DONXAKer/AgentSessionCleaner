from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from time import monotonic, perf_counter
from collections import OrderedDict

from .adapters.base import (
    Adapter,
    is_process_active,
    paths_size,
    process_session_ids,
    recently_written,
)
from .db import Database
from .evidence import EventExtractor, build_candidates
from .locks import Busy, file_lock
from .models import Candidate, Session
from .system import canonical, unsafe_path, temp_roots
from .reports import folder_kind, folder_summary, project_paths


class ScanProgress:
    def __init__(self, db, scan_id, adapters):
        self.db = db
        self.scan_id = scan_id
        self.agents = {a.name: {"found": 0, "processed": 0} for a in adapters}
        self.stage = "processes"
        self.current = None
        self.next_update = 0.0
        self.pending = []
        self.flush_after = 0

    def publish(self, *, force=False):
        now = monotonic()
        if not force and now < self.next_update:
            return
        self.db.update_progress(
            self.scan_id,
            {"stage": self.stage, "current": self.current, "agents": self.agents},
        )
        self.next_update = now + 0.3

    def found(self, session):
        self.agents[self.current]["found"] += 1
        self.stage_row(session)
        self.publish()

    def stage_row(self, session, summary=None, details=()):
        self.pending.append(
            (
                dict(
                    session.as_dict(),
                    folder_summary=summary,
                    analysis="pending" if summary is None else "ready",
                ),
                details,
            )
        )
        if len(self.pending) >= 128 or perf_counter() >= self.flush_after:
            self.flush()

    def flush(self):
        if self.pending:
            self.db.publish_sessions(self.scan_id, self.pending)
            self.pending.clear()
            self.flush_after = perf_counter() + 0.25


class Scanner:
    def __init__(self, db: Database, adapters: list[Adapter]):
        self.db = db
        self.adapters = adapters
        self.priority = (None, ())

    def prioritize(self, scan_id, ids):
        self.priority = (scan_id, tuple(ids))

    def ordered(self, scan_id, sessions):
        queue = OrderedDict(
            (s.uid, s)
            for s in sorted(sessions, key=lambda s: s.updated_at or s.created_at or 0, reverse=True)
        )
        previous = None
        while queue:
            priority = self.priority
            if priority != previous and priority[0] == scan_id:
                for uid in reversed(priority[1]):
                    if uid in queue:
                        queue.move_to_end(uid, last=False)
                previous = priority
            yield queue.popitem(last=False)[1]

    def _lock(self):
        return file_lock(self.db.path.with_name(self.db.path.name + ".scan.lock"), wait=False)

    def recover(self):
        try:
            with self._lock():
                self.db.interrupt_scans()
        except Busy:
            pass

    def start(self, executor=None):
        # Keep ownership from reservation until the worker has finished, even
        # across processes. Kernel releases the lock on abnormal termination.
        owner = ExitStack()
        submitted = False
        try:
            owner.enter_context(self._lock())
            self.db.interrupt_scans()
            scan_id = self.db.create_scan()
            if executor is not None:
                future = executor.submit(self.run, scan_id)
                future.add_done_callback(lambda _: owner.close())
                submitted = True
                return scan_id
            self.run(scan_id)
            return scan_id
        finally:
            if not submitted:
                owner.close()

    def run(self, scan_id: str) -> None:
        sessions: list[Session] = []
        candidates: list[Candidate] = []
        agent_errors: dict[str, str] = {}
        progress = ScanProgress(self.db, scan_id, self.adapters)
        try:
            progress.publish()
            try:
                process_output = process_session_ids()
            except RuntimeError as exc:
                agent_errors["processes"] = str(exc)
                process_output = set()
            progress.stage = "discovery"
            for adapter in self.adapters:
                progress.current = adapter.name
                progress.publish(force=True)
                seen = set()
                try:
                    discovered = adapter.discover(process_output, on_found=progress.found)
                    for session in discovered:
                        if session.uid in seen:
                            agent_errors[adapter.name] = "Повторяющийся ID сессии, очистка отключена"
                            continue
                        seen.add(session.uid)
                        sessions.append(session)
                        if not progress.agents[adapter.name]["found"]:
                            progress.stage_row(session)
                except Exception as exc:
                    agent_errors[adapter.name] = str(exc)
                counts = progress.agents[adapter.name]
                counts["found"] = len(seen)
                counts["error"] = adapter.name in agent_errors
            progress.current = None
            progress.stage = "recovery"
            progress.publish(force=True)
            known = {s.uid for s in sessions}
            writable = {a.name: a for a in self.adapters if not a.read_only}
            for uid, entries in self.db.incomplete_sessions():
                agent, _, sid = uid.partition(":")
                adapter = writable.get(agent)
                if uid in known or not adapter or Path(entries[0][0]).exists():
                    continue
                remaining = []
                for raw, status in entries[1:]:
                    path = Path(raw)
                    if status not in ("error", "blocked") or not path.exists():
                        continue
                    if (
                        not unsafe_path(path)
                        and path.resolve().is_relative_to(adapter.root.resolve())
                        and adapter.owns({"session_id": sid}, path.resolve())
                    ):
                        remaining.append(raw)
                if remaining:
                    sessions.append(
                        Session(
                            agent,
                            sid,
                            f"Остатки сессии · {sid}",
                            "",
                            active=is_process_active(sid, process_output) or recently_written(remaining),
                            storage_paths=remaining,
                            storage_size=paths_size(remaining),
                            error="Основной журнал удалён. Проверьте остатки предыдущей очистки вручную.",
                        )
                    )
                    progress.agents[agent]["found"] += 1
                    progress.stage_row(sessions[-1])
            progress.flush()
            projects = project_paths(s.as_dict() for s in sessions)
            temps = temp_roots()
            progress.stage = "analysis"
            extractor = EventExtractor(self.db)
            path_cache = {}
            for session in self.ordered(scan_id, sessions):
                if progress.current != session.agent:
                    progress.current = session.agent
                    progress.publish(force=True)
                if session.agent in writable:
                    session.storage_size = paths_size(session.storage_paths, session.size_warning)
                events = []
                for path in session.event_files:
                    try:
                        events.extend(extractor.extract(path))
                    except Exception as exc:
                        events.append(
                            {"kind": "warning", "source": path, "line": 0, "warning": str(exc)}
                        )
                found_dirs = build_candidates(session, events, path_cache)
                candidates.extend(found_dirs)
                details = [
                    dict(c.as_dict(), kind=folder_kind(canonical(c.path), projects, temps))
                    for c in found_dirs
                ]
                progress.stage_row(session, folder_summary(details, projects, temps), details)
                progress.agents[session.agent]["processed"] += 1
                progress.publish()
            progress.flush()
            progress.stage = "saving"
            progress.current = None
            progress.publish(force=True)
            self.db.replace_scan_data(scan_id, sessions, candidates)
            status = "completed_with_errors" if agent_errors else "completed"
            self.db.finish_scan(scan_id, status, agent_errors)
            if not agent_errors:
                self.db.maintain()
        except Exception as exc:
            agent_errors["scanner"] = str(exc)
            self.db.finish_scan(scan_id, "failed", agent_errors)
