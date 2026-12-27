from __future__ import annotations

import argparse
import csv
import json
import os
import secrets
import socket
import sys
import threading
import webbrowser
from pathlib import Path

import uvicorn

from . import __version__
from .adapters import NAMES, build_adapters
from .app import create_app
from .cleanup import CleanupService
from .db import Database
from .library import Library
from .locks import Busy, file_lock
from .desktop import tray
from .reports import export_zip, folders, select_sessions, stats
from .scanner import Scanner
from .system import database_path, process_session_ids, temp_roots


def _agent_root(value):
    name, _, raw = value.partition("=")
    if name not in NAMES or not raw:
        raise argparse.ArgumentTypeError("Формат: агент=путь. " + ", ".join(NAMES))
    return name, Path(raw).expanduser().absolute()


def serve(args, db, adapters):
    try:
        with file_lock(db.path.with_name(db.path.name + ".ui.lock"), wait=False):
            return serve_local(args, db, adapters)
    except Busy as exc:
        raise RuntimeError(
            "Интерфейс уже запущен. Откройте его из трея или закройте предыдущую копию."
        ) from exc


def serve_local(args, db, adapters):
    token = secrets.token_urlsafe(32)
    app = create_app(db, adapters, token)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", args.port))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/?token={token}"
        print(f"Agent Session Cleaner: {url}", flush=True)
        if not args.no_browser:
            threading.Timer(0.8, lambda: webbrowser.open(url)).start()
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="info", access_log=False, timeout_graceful_shutdown=3)
        )
        with tray(db, server, url, not args.no_browser):
            server.run(sockets=[sock])


def arguments(argv):
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--db", type=Path)

    def repeated_flags(parser, prefix=""):
        parser.add_argument(
            "--agent-root", dest=prefix + "agent_root", action="append", type=_agent_root
        )
        parser.add_argument("--disable", dest=prefix + "disable", action="append", choices=NAMES)

    common.add_argument("--json", action="store_true")
    common.add_argument("--csv", action="store_true", help="Табличный отчёт в stdout")
    common.add_argument("--port", type=int)
    common.add_argument("--no-browser", action="store_true")
    parser = argparse.ArgumentParser(
        prog="asc", parents=[common], description="Локальная очистка сессий AI CLI"
    )
    parser.add_argument("--version", action="version", version=f"Agent Session Cleaner {__version__}")
    repeated_flags(parser, "global_")
    commands = parser.add_subparsers(dest="command")
    for name in (
        "ui",
        "scan",
        "list",
        "show",
        "folders",
        "stats",
        "clean",
        "delete",
        "history",
        "doctor",
        "cache",
        "agents",
        "library",
        "exclude",
        "include",
        "export",
        "audit",
    ):
        p = commands.add_parser(name, parents=[common])
        repeated_flags(p)
        if name in ("list", "folders", "clean", "stats", "audit"):
            p.add_argument("--agent", choices=NAMES)
            p.add_argument("--project")
            p.add_argument("--inactive", action="store_true")
            p.add_argument("--older-than", type=lambda s: int(s.removesuffix("d")), default=0)
            p.add_argument("--min-size", type=int, default=0, help="Байты")
            p.add_argument("--keep-last", type=int, default=0)
            p.add_argument("--sort", choices=["updated", "size"], default="updated")
            p.add_argument("--desc", action=argparse.BooleanOptionalAction, default=True)
            p.add_argument("--limit", type=int)
            p.add_argument("--search")
        if name in ("clean", "delete"):
            m = p.add_mutually_exclusive_group()
            m.add_argument("--trash", action="store_true")
            m.add_argument("--permanent", action="store_true")
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--yes", action="store_true", help="Подтвердить только корзину")
        if name == "clean":
            p.add_argument("--apply", action="store_true")
        if name in ("delete", "export", "exclude", "include"):
            p.add_argument("ids", nargs="+")
        if name == "export":
            p.add_argument("--output", type=Path, required=True)
        if name == "folders":
            p.add_argument("--temporary", action="store_true")
            p.add_argument("--existing", action="store_true")
        if name == "stats":
            p.add_argument("--by", choices=["agent", "project"], default="agent")
        if name == "library":
            p.add_argument(
                "operation",
                nargs="?",
                choices=["list", "show", "enable", "disable", "trash"],
                default="list",
            )
            p.add_argument("key", nargs="?")
            p.add_argument("--kind", choices=["agent", "skill"])
            p.add_argument("--source", help="Например, codex или shared")
        if name == "show":
            p.add_argument("id")
        if name == "history":
            p.add_argument("batch", nargs="?")
        if name == "cache":
            p.add_argument("action", choices=["stats", "clear", "compact"])
    args = parser.parse_args(argv)
    for key in ("agent_root", "disable"):
        setattr(
            args, key, (vars(args).pop("global_" + key, None) or []) + (getattr(args, key, None) or [])
        )
    if getattr(args, "csv", False) and (
        getattr(args, "json", False)
        or args.command not in ("list", "folders", "stats", "history", "agents")
    ):
        parser.error("--csv доступен для list, folders, stats, history, agents без --json")
    for k, v in dict(
        command="ui",
        db=os.getenv("AGENT_SESSION_CLEANER_DB"),
        port=8765,
        no_browser=False,
        json=False,
        agent_root=[],
        disable=[],
    ).items():
        if getattr(args, k, None) is None:
            setattr(args, k, v)
    if not 0 <= args.port <= 65535 or any(
        getattr(args, k, 0) is not None and getattr(args, k, 0) < 0
        for k in ("limit", "min_size", "older_than", "keep_last")
    ):
        parser.error("Недопустимый порт или отрицательный фильтр")
    return args


def run(a, db, adapters):
    cmd = a.command
    if cmd == "ui":
        return serve(a, db, adapters)
    if cmd == "library":
        library = Library(adapters)
        if a.operation == "list":
            if a.key:
                raise ValueError("Для просмотра используйте asc library show ID")
            listing = library.listing()
            for warning in listing["warnings"]:
                print(warning, file=sys.stderr)
            return [
                i
                for i in listing["items"]
                if (not a.kind or i["kind"] == a.kind) and (not a.source or i["source"] == a.source)
            ]
        if not a.key:
            raise ValueError("Укажите ID из asc library list")
        item = library.detail(a.key)
        if a.operation == "show":
            return item
        if item["protected"]:
            raise ValueError(item["protected"])
        if not sys.stdin.isatty():
            raise ValueError("Для изменения требуется интерактивное подтверждение")
        print(
            f"{a.operation} · {item['path']} · {item['size']} байт. Введите ДА для подтверждения",
            file=sys.stderr,
        )
        if input() != "ДА":
            raise ValueError("Отменено")
        return library.change(a.key, a.operation, item["revision"])
    if cmd == "cache":
        return db.cache(a.action)
    if cmd in ("agents", "doctor"):
        agents = [
            dict(agent=x.name, root=str(x.root), found=x.root.is_dir(), read_only=x.read_only)
            for x in adapters
        ]
        if cmd == "agents":
            return agents
        try:
            processes = len(process_session_ids())
        except RuntimeError as exc:
            processes = str(exc)
        return dict(
            agents=agents, cache=db.cache(), processes=processes, temp=list(map(str, temp_roots()))
        )
    if cmd == "history":
        return db.deletion_results(a.batch) if a.batch else db.history()
    if cmd in ("exclude", "include"):
        values = set(db.settings().get("excluded", []))
        for value in a.ids:
            if value.partition(":")[0] not in NAMES:
                value = str(Path(value).expanduser().resolve())
            (values.add if cmd == "exclude" else values.discard)(value)
        db.configure({"excluded": sorted(values)})
        return sorted(values)
    scan = db.latest_scan()
    if cmd in ("scan", "clean") or not scan:
        sid = Scanner(db, adapters).start()
        scan = db.get_scan(sid)
    sid = scan["id"]
    if cmd == "scan":
        return scan
    if not scan["status"].startswith("completed"):
        raise ValueError(f"Сканирование: {scan}")
    if cmd == "show":
        s = db.get_session(sid, a.id)
        if not s:
            raise ValueError("Неизвестный ID")
        return dict(session=s, candidates=db.list_candidates(sid, a.id))
    if cmd == "export":
        rows = db.get_sessions(sid, a.ids)
        if len(rows) != len(set(a.ids)):
            raise ValueError("Неизвестный ID")
        return export_zip(rows, adapters, a.output)
    if cmd == "delete":
        ids = [i for i in a.ids if ":" in i]
        candidates = [i for i in a.ids if ":" not in i]
    else:
        rows = select_sessions(
            db,
            sid,
            a.agent,
            a.project,
            "inactive" if a.inactive or cmd == "clean" else None,
            a.search,
            a.older_than,
            a.min_size,
            a.sort,
            a.desc,
            a.keep_last,
        )[: a.limit]
        if cmd == "list":
            return [
                dict(
                    id=s["id"],
                    title=s["title"],
                    bytes=s["storage_size"],
                    active=s["active"],
                    updated=s["updated_at"],
                    project=s["cwd"],
                )
                for s in rows
            ]
        if cmd == "stats":
            return stats(rows, a.by)
        if cmd == "folders":
            policy = CleanupService(db, adapters).policy(sid) if a.temporary else None
            return [
                f
                for f in folders(db, sid, rows)
                if (not a.existing or f["exists"])
                and (not policy or (f["temporary"] and not policy.folder_block(f, temporary_only=True)))
            ]
        if cmd == "audit":
            return audit(rows, adapters, a.min_size)
        if a.apply and scan["status"] != "completed":
            raise ValueError(f"Неполное сканирование: {scan['agent_errors']}")
        if a.apply and not (
            a.older_than or a.keep_last or a.agent or a.project or a.min_size or a.search
        ):
            raise ValueError("Укажите фильтр для массовой очистки")
        writable = {x.name for x in adapters if not x.read_only}
        ids = [
            s["id"]
            for s in rows
            if s["agent"] in writable and (s["event_files"] or s["agent"] == "kimi")
        ]
        candidates = []
        if not ids:
            return {"items": [], "total_size": 0, "agent_errors": scan["agent_errors"]}
    service = CleanupService(db, adapters)
    mode = "permanent" if a.permanent else "trash"
    token, preview = service.preview(sid, ids, candidates, mode)
    if a.dry_run or (cmd == "clean" and not a.apply):
        return preview
    confirmation = ""
    if a.permanent or not a.yes:
        if not sys.stdin.isatty() or (a.permanent and a.yes):
            raise ValueError("Требуется интерактивное подтверждение")
        print(json.dumps(preview, ensure_ascii=False, indent=2), file=sys.stderr)
        expected = "УДАЛИТЬ" if a.permanent else "ДА"
        print(
            f"Объектов: {len(preview['items'])}. Введите {expected}: ",
            file=sys.stderr,
            end="",
            flush=True,
        )
        confirmation = input()
        if confirmation != expected:
            raise ValueError("Отменено")
    result = service.execute(token, confirmation)
    if any(i["status"] in ("partial", "success") for i in result["items"]):
        next_scan = Scanner(db, adapters).start()
        result["scan"] = db.get_scan(next_scan)
    return result


def audit(rows, adapters, minimum):
    import hashlib

    duplicates = {}
    for s in rows:
        for path in s["event_files"]:
            p = Path(path)
            if p.is_file() and not p.is_symlink() and p.stat().st_size:
                with p.open("rb") as f:
                    digest = hashlib.file_digest(f, "sha256").hexdigest()
                duplicates.setdefault(digest, []).append(s["id"])
    attachment_rows = []
    for adapter in adapters:
        if adapter.name != "codex":
            continue
        root = adapter.root / "attachments"
        if not root.is_dir():
            continue
        known = {s.id for s in adapter.discover(set())}
        from .adapters.base import path_size

        for p in root.iterdir():
            if not p.is_symlink() and (size := path_size(p)) >= minimum:
                attachment_rows.append(
                    dict(path=str(p), bytes=size, possible_orphan=p.name not in known)
                )
    return dict(
        duplicates=[v for v in duplicates.values() if len(set(v)) > 1], attachments=attachment_rows
    )


def main(argv=None):
    # Windows pipes can default to an ANSI code page without Cyrillic.
    # Configure redirected streams before argparse prints help or errors.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    a = arguments(argv)
    try:
        db = Database(Path(a.db or database_path()).expanduser().resolve())
        cfg = db.settings()
        roots = {k: Path(v) for k, v in cfg.get("roots", {}).items()}
        roots.update(a.agent_root)
        result = run(a, db, build_adapters(roots, set(a.disable) | set(cfg.get("disabled", []))))
        if result is not None:
            if getattr(a, "csv", False):
                if result:
                    writer = csv.DictWriter(sys.stdout, fieldnames=list(result[0]), lineterminator="\n")
                    writer.writeheader()
                    for row in result:
                        writer.writerow(
                            {
                                k: "'" + v
                                if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                                else v
                                for k, v in row.items()
                            }
                        )
            elif a.json or not isinstance(result, list):
                print(json.dumps(result, ensure_ascii=False, indent=None if a.json else 2))
            else:
                for r in result:
                    print("  ".join(f"{k}={v}" for k, v in r.items()) if isinstance(r, dict) else r)
            if isinstance(result, dict) and result.get("status") in (
                "failed",
                "partial",
                "completed_with_errors",
            ):
                raise SystemExit(1)
    except (ValueError, RuntimeError, OSError, EOFError) as exc:
        print(
            json.dumps({"error": str(exc)}, ensure_ascii=False) if a.json else str(exc), file=sys.stderr
        )
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
