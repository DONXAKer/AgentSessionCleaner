from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from send2trash import send2trash

from .adapters import build_adapters
from .adapters.base import Adapter, process_session_ids, recently_written
from .db import Database
from .filesystem import identity, remove
from .reports import folder_kind, project_paths, protected_recent
from .system import canonical, linked, system_path, temp_roots, unsafe_path


PROJECT_MARKERS = {
    ".git",
    ".hg",
    ".svn",
    "package.json",
    "pyproject.toml",
    "setup.py",
    "cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "cmakelists.txt",
    "makefile",
    "composer.json",
    "gemfile",
    "pubspec.yaml",
    "tsconfig.json",
    "dockerfile",
}
SOURCE_DIRS = {"src", "source", "sources", "include", ".git", ".hg", ".svn"}
SOURCE_SUFFIXES = set(
    ".py .pyi .pyw .js .jsx .ts .tsx .mjs .cjs .vue .svelte .html .css .scss .less "
    ".java .kt .kts .scala .swift .m .mm .go .rs .c .h .cc .cpp .cxx .hpp .cs .csproj "
    ".sln .fs .vb .php .rb .dart .lua .sql .r .pl .sh .bash .zsh .ps1 .bat .cmd "
    ".ipynb .ex .exs .erl .clj .hs .asm .zig .proto".split()
)


def check_folder_contents(path: Path, temps):
    for parent in path.parents:
        if parent in temps:
            break
        if parent.name.casefold() in SOURCE_DIRS or any(
            (parent / marker).exists() for marker in (".git", ".hg", ".svn")
        ):
            raise ValueError(f"Внутри репозитория или каталога исходников: {parent}")
    device = path.lstat().st_dev
    stack = [path]
    while stack:
        entry = stack.pop()
        info = entry.lstat()
        name = entry.name.casefold()
        if linked(info) or info.st_dev != device:
            raise ValueError(f"Ссылка или точка подключения: {entry}")
        if name in PROJECT_MARKERS or entry.suffix.casefold() in SOURCE_SUFFIXES:
            raise ValueError(f"Исходники или файлы проекта: {entry}")
        if stat.S_ISDIR(info.st_mode):
            if name in SOURCE_DIRS:
                raise ValueError(f"Каталог исходников: {entry}")
            stack.extend(entry.iterdir())
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Специальный файл: {entry}")


def snapshot(path: Path):
    """Fingerprint every entry without following symlinks or crossing mounts."""
    digest = hashlib.sha256()
    size = 0
    stack = [path]
    root_info = path.lstat()
    device = root_info.st_dev
    while stack:
        entry = stack.pop()
        info = entry.lstat()
        if linked(info) or info.st_dev != device or entry.name == ".git":
            raise ValueError(f"Ссылка или точка подключения: {entry}")
        digest.update(
            repr(
                (
                    str(entry),
                    info.st_dev,
                    info.st_ino,
                    info.st_mode,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )
            ).encode("utf-8", "surrogatepass")
        )
        if stat.S_ISDIR(info.st_mode):
            stack.extend(sorted(entry.iterdir()))
        elif stat.S_ISREG(info.st_mode):
            size += info.st_size
        else:
            raise ValueError(f"Специальный файл: {entry}")
    return dict(
        size=size,
        fingerprint=digest.hexdigest(),
        identity=identity(root_info),
        resolved=str(path.resolve(strict=True)),
    )


def overlaps(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


class Policy:
    def __init__(self, db, adapters, scan_id):
        self.db = db
        self.adapters = adapters
        self.errors = db.get_scan(scan_id)["agent_errors"]
        self.sessions = {s["id"]: s for s in db.list_sessions(scan_id)}
        self.links = {}
        self.temps = temp_roots()
        self.projects = project_paths(self.sessions.values())
        self.storage = {}
        self.agent_roots = {a.root.resolve() for a in adapters.values() if a.name != "aider"}
        cfg = db.settings()
        self.agent_roots.update(a.root.resolve() for a in build_adapters() if a.name != "aider")
        self.agent_roots.update(canonical(v) for k, v in cfg.get("roots", {}).items() if k != "aider")
        self.recent = protected_recent(self.sessions.values(), cfg.get("keep_last", 0))
        self.excluded = set(cfg.get("excluded", []))
        self.protected = [Path(p).resolve() for p in self.excluded if Path(p).is_absolute()]
        self.protected.append(db.path.resolve())
        self.protected.extend((Path.home() / name).resolve() for name in (".ssh", ".aws", ".gnupg"))
        for uid, s in self.sessions.items():
            for p in s["storage_paths"]:
                self.storage.setdefault(canonical(p), set()).add(uid)
        self.descendants = {}
        resolved = {}
        for path, uid in db.links(scan_id):
            if path not in resolved:
                resolved[path] = canonical(path)
            key = resolved[path]
            if key not in self.links:
                self.links[key] = set()
                for parent in key.parents:
                    self.descendants.setdefault(parent, []).append(self.links[key])
            self.links[key].add(uid)
        self.refresh_processes()

    def refresh_processes(self):
        self.process_error = None
        try:
            self.processes = process_session_ids()
        except RuntimeError as exc:
            self.processes = set()
            self.process_error = str(exc)

    def inactive_reason(self, uid):
        s = self.sessions[uid]
        if uid in self.recent:
            return "Сохранена как одна из последних сессий проекта"
        if uid in self.excluded or (
            s["cwd"] and any(Path(s["cwd"]).resolve().is_relative_to(p) for p in self.protected)
        ):
            return "Сессия или проект исключены"
        if self.process_error:
            return self.process_error
        if (
            s["active"]
            or recently_written(s["event_files"])
            or any(s["session_id"] in p for p in self.processes)
        ):
            return "Сессия активна или недавно изменена"
        if s["agent"] == "kimi":
            folder = Path(s["storage_paths"][0])
            if recently_written([folder / "state.json", *(folder / "presence").glob("*")]):
                return "Активная сессия Kimi"
        return None

    def temporary_folder(self, path):
        return folder_kind(path, self.projects, self.temps) == "temporary"

    def folder_block(self, folder, *, temporary_only=False):
        # Listing can offer a confirmation, but cannot authorize a deletion.
        kind = folder_kind(canonical(folder["path"]), self.projects, self.temps)
        return self.check(
            dict(
                type="candidate",
                session_uid=folder["session_id"],
                path=folder["path"],
                temporary_only=temporary_only,
                external_confirmed=kind == "external",
            )
        )

    def check(self, item):
        try:
            return self._check(item)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            return f"Не удалось проверить путь: {exc}"

    def _check(self, item):
        raw = Path(item["path"])
        if unsafe_path(raw):
            return "Ссылка, сетевой или небезопасный путь"
        path = raw.resolve(strict=True)
        if path in self.temps or any(
            p.is_relative_to(path)
            for p in (
                Path.home().resolve(),
                Path.cwd().resolve(),
                *self.projects,
                *self.agent_roots,
                *self.temps,
            )
        ):
            return "Защищённый корень или его родитель"
        if any(overlaps(path, p) for p in self.protected):
            return "Защищённый путь или исключение"
        temporary = any(path.is_relative_to(p) for p in self.temps)
        if not temporary and system_path(path):
            return "Системный каталог"
        uid = item["session_uid"]
        s = self.sessions[uid]
        adapter = self.adapters.get(s["agent"])
        if s["agent"] in self.errors:
            return "Ошибка сканирования агента"
        if not adapter or adapter.read_only:
            return "Агент доступен только для чтения"
        if item["type"] == "session":
            root = adapter.root.resolve()
            if item["path"] not in s["storage_paths"] or not path.is_relative_to(root) or path == root:
                return "Путь вне хранилища сессии"
            if any(path.is_relative_to(r) for r in self.agent_roots if r != root):
                return "Путь другого агента"
            if self.storage[path] != {uid}:
                return "Общее хранилище"
            if not adapter.owns(s, path):
                return "Принадлежность файла сессии не подтверждена"
            return self.inactive_reason(uid)
        if item.get("temporary_only") and not self.temporary_folder(path):
            return "Вне временных папок или внутри проекта"
        if ".git" in path.parts or (path / ".git").exists():
            return "Репозиторий Git"
        if not path.is_dir() or any(path.is_relative_to(r) for r in self.agent_roots):
            return "Служебное хранилище или не каталог"
        outside = folder_kind(path, self.projects, self.temps) == "external"
        if outside and item.get("external_confirmed"):
            if path.parent in (Path.home().resolve(), Path(path.anchor)) or any(
                part.startswith(".") for part in path.parts
            ):
                return "Защищённый внешний каталог"
        elif not temporary and not any(
            path.is_relative_to(Path(p).resolve())
            for p in s["workspace_roots"]
            if p and Path(p).is_absolute() and Path(p) != Path(Path(p).anchor)
        ):
            return "Вне рабочих и временных каталогов"
        if self.errors.keys() - {"processes"}:
            return "Неполное сканирование, проверьте ошибки агентов"
        linked_sessions = {uid}
        for parent in (path, *path.parents):
            linked_sessions.update(self.links.get(parent, ()))
        for owners in self.descendants.get(path, ()):
            linked_sessions.update(owners)
        for owner in linked_sessions:
            if reason := self.inactive_reason(owner):
                return reason
        check_folder_contents(path, self.temps)
        return None


class ScanChanged(ValueError):
    """Selection no longer belongs to the current completed scan."""


class CleanupService:
    def __init__(self, db: Database, adapters: list[Adapter]):
        self.db = db
        self.adapters = {a.name: a for a in adapters}

    def policy(self, scan_id):
        return Policy(self.db, self.adapters, scan_id)

    def require_current_scan(self, scan_id):
        scan = self.db.latest_scan()
        if scan and scan["status"] == "running":
            raise ScanChanged("Идёт сканирование. Дождитесь окончания и выберите объекты заново.")
        if not scan or not scan["status"].startswith("completed"):
            raise ScanChanged("Нет готового списка. Нажмите «Сканировать» и дождитесь завершения.")
        if scan["id"] != scan_id:
            raise ScanChanged("Список обновился. Проверьте новые данные и повторите выбор.")

    def options(self, scan_id, session_ids, candidate_ids, temporary_only=False):
        self.require_current_scan(scan_id)
        if temporary_only and session_ids:
            raise ValueError("Выберите только временные папки")
        selected, explicit = set(session_ids), set(candidate_ids)
        policy = self.policy(scan_id)
        if not selected.issubset(policy.sessions):
            raise ValueError("Сессия отсутствует в снимке")
        items = []
        for uid in sorted(selected):
            session = policy.sessions[uid]
            paths = session["storage_paths"]
            if not paths:
                continue
            reasons = [policy.check(dict(type="session", session_uid=uid, path=p)) for p in paths]
            items.append(
                dict(
                    kind="session",
                    id=uid,
                    title=session["title"],
                    paths=paths,
                    size=session["storage_size"],
                    checked=False,
                    blocked=next((r for r in reasons if r), None),
                )
            )
        grouped = {}
        for folder in self.db.folder_rows(scan_id):
            if folder["session_id"] not in selected and folder["id"] not in explicit:
                continue
            if not (folder["exists"] and folder["is_dir"]):
                continue
            path = canonical(folder["path"])
            grouped.setdefault(path, []).append(folder)
        for path, group in grouped.items():
            f = max(group, key=lambda x: (x["id"] in explicit, x["confidence"] != "inferred"))
            kind = folder_kind(path, policy.projects, policy.temps)
            blocked = policy.check(
                dict(
                    type="candidate",
                    session_uid=f["session_id"],
                    path=f["path"],
                    temporary_only=temporary_only,
                    external_confirmed=kind == "external",
                )
            )
            auto = kind == "temporary" and f["confidence"] in ("created", "command")
            items.append(
                dict(
                    kind=kind,
                    id=f["id"],
                    paths=[f["path"]],
                    size=f["size"],
                    confidence=f["confidence"],
                    blocked=blocked,
                    checked=not blocked and kind != "external" and (auto or f["id"] in explicit),
                )
            )
        parents = {canonical(i["paths"][0]): i for i in items if i["kind"] != "session"}
        for path, item in parents.items():
            item["ancestors"] = [parents[p]["id"] for p in path.parents if p in parents]
            if not item["checked"]:
                for parent in path.parents:
                    if parent in parents:
                        parents[parent]["checked"] = False
        return {"items": items}

    def preview(
        self,
        scan_id,
        session_ids,
        candidate_ids,
        mode="trash",
        *,
        temporary_only=False,
        confirmed_external_ids=(),
    ):
        if temporary_only and session_ids:
            raise ValueError("Для очистки временных папок нельзя выбирать сессии")
        if mode not in ("trash", "permanent"):
            raise ValueError("Неизвестный режим удаления")
        self.require_current_scan(scan_id)
        sessions = self.db.get_sessions(scan_id, session_ids)
        candidates = self.db.get_candidates(scan_id, candidate_ids)
        if len(sessions) != len(set(session_ids)) or len(candidates) != len(set(candidate_ids)):
            raise ValueError("Элементы не найдены в снимке")
        if not sessions and not candidates:
            raise ValueError("Нет выбранных объектов")
        policy = self.policy(scan_id)
        proposed = []
        for s in sessions:
            for i, path in enumerate(s["storage_paths"]):
                proposed.append(
                    dict(
                        type="session",
                        key=f"session:{s['id']}:{i}",
                        id=s["id"],
                        session_uid=s["id"],
                        path=path,
                        title=s["title"],
                        agent=s["agent"],
                    )
                )
        for c in candidates:
            proposed.append(
                dict(
                    type="candidate",
                    key=f"candidate:{c['id']}",
                    id=c["id"],
                    session_uid=c["session_id"],
                    path=c["path"],
                    confidence=c["confidence"],
                    temporary_only=temporary_only,
                    external_confirmed=c["id"] in confirmed_external_ids,
                    linked_session_ids=sorted(policy.links.get(canonical(c["path"]), [])),
                )
            )
        items, duplicates, accepted = [], [], set()
        for item in sorted(proposed, key=lambda x: len(Path(x["path"]).parts)):
            path = Path(item["path"])
            block = policy.check(item)
            if not block:
                resolved = path.resolve()
                parent = next((p for p in (resolved, *resolved.parents) if p in accepted), None)
                if parent:
                    duplicates.append(dict(id=item["id"], path=str(path), parent=str(parent)))
                    continue
                try:
                    item.update(snapshot(path))
                    accepted.add(resolved)
                except (OSError, ValueError) as exc:
                    block = str(exc)
            items.append({"size": 0, **item, "blocked": block})
        result = dict(
            scan_id=scan_id,
            mode=mode,
            items=items,
            duplicates=duplicates,
            total_size=sum(i["size"] for i in items if not i["blocked"]),
        )
        return self.db.create_preview(result), result

    def execute(self, token, confirmation=""):
        batch = self.db.get_batch(token)
        if not batch or batch["preview"].get("mode") not in ("trash", "permanent"):
            raise ValueError("Повторите предпросмотр")
        preview = batch["preview"]
        if preview["mode"] == "permanent" and confirmation != "УДАЛИТЬ":
            raise ValueError("Введите УДАЛИТЬ")
        if any(not i["blocked"] and not i.get("identity") for i in preview["items"]):
            raise ValueError("Повторите предпросмотр после обновления")
        self.db.claim(token)
        try:
            self._apply(token, preview)
            results = self.db.deletion_results(token)
            status = "completed" if all(r["status"] == "success" for r in results) else "partial"
        except Exception:
            self.db.set_batch_status(token, "failed")
            raise
        self.db.set_batch_status(token, status)
        return dict(id=token, status=status, items=results)

    def _apply(self, token, preview):
        policy = self.policy(preview["scan_id"])
        successes = {}
        failed = set()

        def validate(item):
            if snapshot(Path(item["path"]))["fingerprint"] != item["fingerprint"]:
                raise ValueError("Объект изменился после предпросмотра")
            policy.refresh_processes()
            reason = policy.check(item)
            if reason:
                raise ValueError(reason)
            if self.db.latest_scan()["id"] != preview["scan_id"]:
                raise ValueError("Список обновился. Выберите объекты заново.")

            if (
                preview["mode"] == "trash"
                and os.name == "nt"
                and send2trash.__module__.endswith(".legacy")
            ):
                raise OSError("Установите pywin32 для проверки переноса в корзину")

        def primary(item):
            return (
                item["type"] == "session"
                and item["path"] == policy.sessions[item["id"]]["storage_paths"][0]
            )

        for item in sorted(preview["items"], key=primary):
            uid = item["session_uid"]
            try:
                if item["blocked"]:
                    raise ValueError(item["blocked"])
                if primary(item) and uid in failed:
                    raise ValueError("Журнал сохранён из-за ошибки очистки связанных данных")
                trash = send2trash if preview["mode"] == "trash" else None
                remove(item, trash, lambda: validate(item))
            except Exception as exc:
                if item["type"] == "session":
                    failed.add(uid)
                self.db.save_deletion_result(
                    token, item, "blocked" if isinstance(exc, ValueError) else "error", str(exc)
                )
                continue
            self.db.save_deletion_result(token, item, "success")
            if item["type"] == "session":
                successes.setdefault(item["id"], []).append(item)
        complete = {}
        for uid, items in successes.items():
            session = policy.sessions[uid]
            if {i["path"] for i in items} == set(session["storage_paths"]):
                complete.setdefault(session["agent"], []).append(session)
        for agent, sessions in complete.items():
            try:
                backup = self.adapters[agent].update_indexes(
                    sessions, self.db.path.parent / "index-backups" / token
                )
            except Exception as exc:
                for session in sessions:
                    self.db.save_deletion_result(
                        token, successes[session["id"]][-1], "partial", f"Ошибка индекса: {exc}"
                    )
            else:
                if backup:
                    for session in sessions:
                        self.db.save_deletion_result(
                            token, successes[session["id"]][-1], "success", backup_path=backup
                        )
