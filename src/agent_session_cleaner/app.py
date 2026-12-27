from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .adapters import NAMES
from .adapters.base import Adapter
from .cleanup import CleanupService, ScanChanged
from .db import Database
from .library import Library
from .locks import Busy
from .reports import (
    folder_kind,
    folder_summary,
    project_paths,
    annotate,
    folders,
    select_sessions,
    stats,
    unique_size,
)
from .scanner import Scanner
from .system import canonical, temp_roots
from .security import LocalAuthMiddleware


class PreviewRequest(BaseModel):
    scan_id: str
    mode: Literal["trash", "permanent"] = "trash"
    session_ids: list[str] = Field(default_factory=list)
    candidate_ids: list[str] = Field(default_factory=list)
    temporary_only: bool = False
    confirmed_external_ids: list[str] = Field(default_factory=list)


class ExecuteRequest(BaseModel):
    token: str
    confirmation: str = ""


class LibraryChange(BaseModel):
    action: Literal["enable", "disable", "trash"]
    revision: str = Field(min_length=64, max_length=64)
    confirm: bool = False


class Settings(BaseModel):
    excluded: list[str] = Field(default_factory=list)
    disabled: list[str] = Field(default_factory=list)
    roots: dict[str, str] = Field(default_factory=dict)
    cache_enabled: bool = True
    retain: int = Field(default=5, ge=1, le=100)


class AppService:
    def __init__(self, db: Database, adapters: list[Adapter]):
        self.db = db
        self.adapters = adapters
        self.scanner = Scanner(db, adapters)
        self.cleanup = CleanupService(db, adapters)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-scan")


def _scan_or_latest(service: AppService, scan_id: str | None) -> dict:
    scan = service.db.get_scan(scan_id) if scan_id else service.db.latest_scan()
    if scan is None:
        raise HTTPException(status_code=404, detail="Сканирование не найдено")
    return scan


def create_app(db: Database, adapters: list[Adapter], token: str) -> FastAPI:
    service = AppService(db, adapters)
    service.scanner.recover()

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            service.executor.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(
        lifespan=lifespan, title="Agent Session Cleaner", docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.service = service
    app.add_middleware(LocalAuthMiddleware, token=token)

    @app.post("/api/scans", status_code=202)
    def start_scan():
        try:
            scan_id = service.scanner.start(service.executor)
        except Busy as exc:
            raise HTTPException(409, "Сканирование уже выполняется") from exc
        return service.db.get_scan(scan_id)

    @app.get("/api/scans/{scan_id}")
    def get_scan(scan_id: str):
        return _scan_or_latest(service, scan_id)

    @app.post("/api/scans/{scan_id}/priority")
    def priority(scan_id: str, ids: list[str]):
        if _scan_or_latest(service, scan_id)["status"] == "running":
            service.scanner.prioritize(scan_id, ids[:51])
        return {"ok": True}

    @app.get("/api/sessions")
    def list_sessions(
        scan_id: str | None = None,
        agent: str | None = None,
        project: str | None = None,
        status: Literal["active", "inactive", "archived"] | None = None,
        q: str | None = None,
        sort: Literal[
            "size",
            "updated",
            "title",
            "agent",
            "temporary_count",
            "temporary_bytes",
            "project_count",
            "project_bytes",
            "external_count",
            "external_bytes",
        ] = "updated",
        desc: bool = True,
        older: int = 0,
        minimum: int = 0,
        offset: int = 0,
        limit: int | None = None,
    ):
        scan = _scan_or_latest(service, scan_id)
        running = scan["status"] == "running"
        complete = scan["status"].startswith("completed")
        fallback = None
        if running:
            all_rows = db.live_sessions(scan["id"])
        else:
            all_rows = db.list_sessions(scan["id"]) if complete else []
        if not complete and (
            not running or scan.get("progress", {}).get("stage") in (None, "processes", "discovery")
        ):
            fallback = db.last_complete()
            if fallback:
                seen = {r["id"] for r in all_rows}
                all_rows.extend(
                    dict(r, analysis="cached") for r in db.list_sessions(fallback) if r["id"] not in seen
                )
        category, _, metric = sort.partition("_")
        sessions = select_sessions(
            db, scan["id"], agent, project, status, q, older, minimum, sort, desc, rows=all_rows
        )
        total = len(sessions)
        start = max(0, offset)
        targets = sessions if metric else sessions[start:][:limit]
        if complete or fallback:
            by_session = {r["id"]: [] for r in targets if "folder_summary" not in r}
            if by_session:
                for folder in db.folder_rows(fallback or scan["id"]):
                    if folder["session_id"] in by_session:
                        by_session[folder["session_id"]].append(folder)
                projects = project_paths(all_rows)
                temps = temp_roots()
                for r in targets:
                    if r["id"] in by_session:
                        r.setdefault("analysis", "ready")
                        r["folder_summary"] = folder_summary(by_session[r["id"]], projects, temps)
        if metric:
            ready = [s for s in sessions if s.get("folder_summary") is not None]
            pending = [s for s in sessions if s.get("folder_summary") is None]
            ready.sort(key=lambda s: s["folder_summary"][category][metric], reverse=desc)
            sessions = ready + pending
        page = sessions[start:][:limit]
        cfg = db.settings()
        writable = {a.name for a in adapters if not a.read_only}
        for row in all_rows:
            row["blocked"] = (
                scan["agent_errors"].get("processes")
                or scan["agent_errors"].get(row["agent"])
                or (
                    "Только чтение"
                    if row["agent"] not in writable
                    else "Активна"
                    if row["active"]
                    else "Исключена"
                    if any(v in cfg.get("excluded", []) for v in (row["id"], row["cwd"]))
                    else None
                )
            )
        agents = [
            {
                "name": adapter.name,
                "root": str(adapter.root),
                "count": sum(1 for item in all_rows if item["agent"] == adapter.name),
                "read_only": adapter.read_only,
                "error": scan["agent_errors"].get(adapter.name),
            }
            for adapter in adapters
        ]
        return dict(
            scan=scan,
            sessions=page,
            fallback_scan_id=fallback,
            can_delete=complete,
            loaded_bytes=sum(
                r["storage_size"] for r in all_rows if r.get("analysis") not in ("pending", "cached")
            ),
            selectable_ids=[s["id"] for s in sessions if not s["blocked"]] if complete else [],
            pending_ids=[s["id"] for s in sessions if not s["blocked"]] if running else [],
            agents=agents,
            total=total,
            eligible=sum(s["storage_size"] for s in all_rows if not s["blocked"]),
            projects=sorted({s["cwd"] for s in all_rows if s["cwd"]}),
            stats=stats(all_rows),
        )

    @app.get("/api/folders")
    def folder_list(scan_id: str, offset: int = 0, q: str = "", temporary: bool = False):
        _scan_or_latest(service, scan_id)
        rows = [
            f
            for f in folders(db, scan_id, db.list_sessions(scan_id))
            if f["exists"]
            and f["is_dir"]
            and q.casefold() in f["path"].casefold()
            and (not temporary or f["temporary"])
        ]
        policy = service.cleanup.policy(scan_id)
        for f in rows if temporary else rows[offset : offset + 50]:
            f["kind"] = folder_kind(canonical(f["path"]), policy.projects, policy.temps)
            f["blocked"] = policy.folder_block(f, temporary_only=temporary)
        if temporary:
            rows = [f for f in rows if not f["blocked"]]
        return dict(
            total=len(rows),
            size=unique_size((f["path"], f["size"]) for f in rows),
            folders=rows[offset : offset + 50],
            selectable_ids=[f["id"] for f in rows] if temporary else [],
        )

    library = Library(adapters)

    @app.get("/api/library")
    def library_list():
        return library.listing()

    @app.get("/api/library/{key}")
    def library_entry(key: str):
        try:
            return library.detail(key)
        except (ValueError, OSError) as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/library/{key}")
    def library_change(key: str, request: LibraryChange):
        if not request.confirm:
            raise HTTPException(400, "Подтвердите действие")
        try:
            return library.change(key, request.action, request.revision)
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/history")
    def history():
        return db.history()

    @app.get("/api/settings")
    def settings():
        return dict(config=Settings(**db.settings()), cache=db.cache(), agents=NAMES)

    @app.put("/api/settings")
    def configure(request: Settings):
        if (set(request.disabled) | set(request.roots)) - set(NAMES) or any(
            not Path(p).is_absolute() for p in request.roots.values()
        ):
            raise HTTPException(400, "Проверьте имена агентов и абсолютные пути")
        db.configure(request.model_dump())
        return settings()

    @app.get("/api/sessions/{session_id:path}")
    def get_session(session_id: str, scan_id: str | None = None):
        scan = _scan_or_latest(service, scan_id)
        if not scan["status"].startswith("completed"):
            if scan["status"] == "running":
                detail = db.live_detail(scan["id"], session_id)
                if detail:
                    return detail
            fallback = db.last_complete()
            if fallback:
                scan = db.get_scan(fallback)
        session = service.db.get_session(scan["id"], session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Сессия не найдена")
        candidates = db.list_candidates(scan["id"], session_id)
        policy = service.cleanup.policy(scan["id"])
        for c in candidates:
            annotate(c, session, policy.temps)
            c["kind"] = folder_kind(canonical(c["path"]), policy.projects, policy.temps)
            c["blocked"] = policy.folder_block(c) if c["exists"] else "Уже отсутствует"
            c["temporary_selectable"] = bool(
                c["temporary"]
                and not c["blocked"]
                and policy.temporary_folder(Path(c["path"]).resolve())
            )
        return dict(session=session, candidates=candidates)

    @app.post("/api/deletions/options")
    def options(request: PreviewRequest):
        try:
            return service.cleanup.options(
                request.scan_id, request.session_ids, request.candidate_ids, request.temporary_only
            )
        except ScanChanged as exc:
            raise HTTPException(409, detail={"code": "scan_changed", "message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/deletions/preview")
    def preview(request: PreviewRequest):
        try:
            token, result = service.cleanup.preview(
                request.scan_id,
                list(set(request.session_ids)),
                list(set(request.candidate_ids)),
                request.mode,
                temporary_only=request.temporary_only,
                confirmed_external_ids=set(request.confirmed_external_ids),
            )
            return {"token": token, **result}
        except ScanChanged as exc:
            raise HTTPException(409, detail={"code": "scan_changed", "message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/deletions")
    def execute(request: ExecuteRequest):
        try:
            return service.cleanup.execute(request.token, request.confirmation)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/deletions/{batch_id}")
    def deletion(batch_id: str):
        batch = service.db.get_batch(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="Операция не найдена")
        return {**batch, "items": service.db.deletion_results(batch_id)}

    web_root = Path(__file__).parent / "web"
    app.mount("/static", StaticFiles(directory=web_root), name="static")

    @app.get("/")
    def index():
        html = (web_root / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(
            html.replace("{{version}}", __version__), headers={"Cache-Control": "no-store"}
        )

    return app
