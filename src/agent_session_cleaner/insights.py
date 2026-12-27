"""Read-only, snapshot-scoped views for the local web application."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from .evidence import extract_calls
from .reports import export_zip, folder_kind, unique_size
from .system import canonical, unsafe_path


def journal_files(session, adapters):
    adapter = adapters.get(session["agent"])
    if not adapter:
        return
    root = adapter.root.resolve()
    for raw in dict.fromkeys(session["event_files"]):
        path = Path(raw)
        if path.suffix.lower() not in (".json", ".jsonl"):
            continue
        if not path.resolve().is_relative_to(root) or unsafe_path(path) or not path.is_file():
            raise ValueError("Небезопасный или недоступный журнал")
        yield path


def records(path):
    if path.suffix.lower() == ".json":
        if path.stat().st_size > 64 * 1024**2:
            raise ValueError("JSON больше 64 МБ. Используйте экспорт журнала.")
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        rows = doc.get("messages", [doc]) if isinstance(doc, dict) else doc
        yield from (row for row in rows if isinstance(row, dict))
        return
    with path.open(encoding="utf-8-sig", errors="replace") as stream:
        for i, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
                if isinstance(row, dict):
                    yield row
            except (ValueError, RecursionError):
                yield {"type": "error", "message": f"Строка {i} не разобрана"}


def plain(value):
    if isinstance(value, list):
        return "\n".join(plain(v) for v in value)
    if isinstance(value, dict):
        return plain(value.get("text") or value.get("content") or "")
    return value if isinstance(value, str) else ""


def journal(session, adapters):
    result = dict(dialog=[], commands=[], files=[], errors=[], metadata={})
    meta = result["metadata"]
    if session.get("error"):
        result["errors"].append(session["error"])
    for path in journal_files(session, adapters):
        for line, row in enumerate(records(path), 1):
            data = row.get("payload")
            if not isinstance(data, dict):
                data = row
            msg = data.get("message")
            if not isinstance(msg, dict):
                msg = data
            role = msg.get("role") or msg.get("type")
            for obj in (row, data, msg):
                for key in ("model", "model_name", "cost_usd", "total_cost_usd"):
                    if isinstance(obj.get(key), (int, float, str)):
                        meta[key] = obj[key]
                usage = obj.get("usage")
                if isinstance(obj.get("info"), dict):
                    usage = obj["info"].get("total_token_usage") or usage
                if isinstance(usage, dict):
                    for key in ("total_tokens", "input_tokens", "output_tokens"):
                        if isinstance(usage.get(key), int):
                            meta[key] = usage[key]
            if role in ("assistant", "user", "gemini", "model", "user_message", "agent_message"):
                text = plain(msg.get("content") or msg.get("parts") or msg.get("message")).strip()
                if text:
                    speaker = "Вы" if role in ("user", "user_message") else "Агент"
                    entry = f"{speaker}\n{text}"
                    if result["dialog"][-1:] != [entry]:
                        result["dialog"].append(entry)
            if role in ("error", "api_error") or data.get("error"):
                result["errors"].append(str(data.get("error") or data.get("message") or data))
            if role in ("function_call_output", "custom_tool_call_output", "tool"):
                result["commands"].append(
                    "Результат\n" + str(msg.get("output") or msg.get("content") or "")
                )
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        result["commands"].append("Результат\n" + plain(block))
            for call in extract_calls(row, str(path), line):
                args = call.get("args")
                result["commands"].append(f"{call['tool']}\n{json.dumps(args, ensure_ascii=False)}")
                patch = args
                if isinstance(args, dict):
                    for key in ("path", "file", "file_path", "filePath", "target_file"):
                        if isinstance(args.get(key), str):
                            result["files"].append(f"{call['tool']} · {args[key]}")
                    patch = args.get("patch") or args.get("input")
                if isinstance(patch, str):
                    result["files"].extend(
                        re.findall(r"^\*\*\* (?:Add|Delete|Update) File: (.+)$", patch, re.M)
                    )
    result["files"] = list(dict.fromkeys(result["files"]))
    if not any(result.values()):
        result["errors"].append("В доступных журналах нет поддерживаемых записей.")
    if session["agent"] in ("codex", "claude") and re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]*", session["session_id"]
    ):
        result["resume"] = (
            "codex resume " if session["agent"] == "codex" else "claude --resume "
        ) + session["session_id"]
    return result


def recommendations(service, scan_id):
    policy = service.cleanup.policy(scan_id)
    rows = policy.sessions
    groups = {}
    for c in service.db.folder_rows(scan_id):
        if c["exists"] and c["is_dir"] and c["session_id"] in rows:
            groups.setdefault(canonical(c["path"]), []).append(c)
    totals = {}
    categories = {}
    choices = []
    for path, group in groups.items():
        kind = folder_kind(path, policy.projects, policy.temps)
        c = max(group, key=lambda f: f["confidence"] != "inferred")
        blocked = policy.folder_block(c)
        auto = not blocked and kind == "temporary" and c["confidence"] in ("created", "command")
        reason = blocked or (
            "Создание не подтверждено"
            if c["confidence"] == "inferred"
            else {
                "temporary": "Создание подтверждено"
                if c["confidence"] == "created"
                else "Команда создания",
                "external": "Требуется поштучное подтверждение",
                "project": "В рабочем проекте",
            }[kind]
        )
        totals[path] = c["size"]
        categories[path] = kind
        choices.append(
            dict(
                id=c["id"],
                session=c["session_id"],
                path=c["path"],
                canonical=os.path.normcase(str(path)).replace(os.sep, "/"),
                kind=kind,
                size=c["size"],
                blocked=blocked,
                auto=auto,
                reason=reason,
                owners=[i["session_id"] for i in group],
            )
        )
    unsafe_parents = {p for item in choices if not item["auto"] for p in canonical(item["path"]).parents}
    for item in choices:
        if item["auto"] and canonical(item["path"]) in unsafe_parents:
            item.update(auto=False, reason="Вложенные папки требуют проверки")
    choices.sort(key=lambda i: i["size"], reverse=True)
    by_agent = {}
    for path, group in groups.items():
        if categories[path] == "temporary":
            for name in {rows[c["session_id"]]["agent"] for c in group}:
                by_agent.setdefault(name, []).append((path, totals[path]))
    return dict(
        items=choices,
        temporary=unique_size((p, b) for p, b in totals.items() if categories[p] == "temporary"),
        available=unique_size((i["path"], i["size"]) for i in choices if i["auto"]),
        by_agent={k: unique_size(v) for k, v in by_agent.items()},
        largest=[
            dict(id=r["id"], title=r["title"], size=r["storage_size"])
            for r in sorted(rows.values(), key=lambda r: r["storage_size"], reverse=True)[:10]
        ],
    )


def register_insights(app, service, adapters):
    db = service.db
    sources = {a.name: a for a in adapters}

    def current(scan_id):
        try:
            service.cleanup.require_current_scan(scan_id)
        except ValueError as exc:
            raise HTTPException(409, detail={"code": "scan_changed", "message": str(exc)}) from exc

    @app.get("/api/recommendations")
    def suggestions(scan_id: str):
        current(scan_id)
        return recommendations(service, scan_id)

    @app.get("/api/duplicates")
    def duplicates(scan_id: str):
        current(scan_id)
        groups = {}
        errors = []
        for s in db.list_sessions(scan_id):
            try:
                for path in journal_files(s, sources):
                    if path.stat().st_size:
                        with path.open("rb") as f:
                            digest = hashlib.file_digest(f, "sha256").hexdigest()
                        groups.setdefault(digest, {})[s["id"]] = dict(
                            id=s["id"], title=s["title"], path=str(path)
                        )
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
        return dict(groups=[list(g.values()) for g in groups.values() if len(g) > 1], errors=errors)

    @app.get("/api/journal")
    def read_journal(scan_id: str, uid: str):
        s = db.get_session(scan_id, uid)
        if not s:
            detail = db.live_detail(scan_id, uid)
            s = detail["session"] if detail else None
            if not s and (db.get_scan(scan_id) or {}).get("status") in (
                "running",
                "interrupted",
                "failed",
            ):
                s = db.get_session(db.last_complete(), uid)
        if not s:
            raise HTTPException(404, "Сессия ещё не загружена")
        try:
            return journal(s, sources)
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/export")
    def export(scan_id: str, ids: list[str]):
        sessions = db.get_sessions(scan_id, list(dict.fromkeys(ids)))
        if not sessions or len(sessions) != len(set(ids)):
            raise HTTPException(400, "Не все сессии доступны для экспорта")
        directory = tempfile.TemporaryDirectory()
        path = Path(directory.name) / "sessions.zip"
        try:
            export_zip(sessions, adapters, path)
            return FileResponse(
                path, filename="sessions.zip", background=BackgroundTask(directory.cleanup)
            )
        except (OSError, ValueError) as exc:
            directory.cleanup()
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/reveal")
    def reveal(scan_id: str, uid: str):
        s = db.get_session(scan_id, uid)
        if not s or not s["storage_paths"]:
            raise HTTPException(404, "Нет локального хранилища")
        path = Path(s["storage_paths"][0])
        try:
            source = sources.get(s["agent"])
            if (
                not source
                or unsafe_path(path)
                or not path.resolve().is_relative_to(source.root.resolve())
            ):
                raise ValueError("Недоступный путь")
            directory = path if path.is_dir() else path.parent
            if not directory.is_dir() or not directory.resolve().is_relative_to(source.root.resolve()):
                raise ValueError("Каталог недоступен")
            if sys.platform == "win32":
                os.startfile(str(directory))
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(directory)])
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True}

    @app.get("/api/diagnostics")
    def diagnostics():
        return [
            dict(
                name=a.name,
                path=str(a.root),
                found=a.root.is_dir(),
                cli=shutil.which(a.name),
                read_only=a.read_only,
            )
            for a in adapters
        ]
