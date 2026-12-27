"""Local instruction files. Clients only address entries by opaque IDs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from send2trash import send2trash

from .cleanup import snapshot
from .filesystem import _directory_fd, _restore, _verify, _windows_parents, remove
from .system import unsafe_path

MAX_TEXT = 2 * 1024 * 1024
SOURCES = {"codex", "claude", "kimi", "qwen", "gemini", "copilot", "cursor", "opencode"}
DISABLED = ".asc-disabled"


def _read(path):
    if unsafe_path(path) or not path.is_file():
        raise ValueError("Недопустимый путь к определению")
    with path.open("rb") as stream:
        raw = stream.read(MAX_TEXT + 1)
    if len(raw) > MAX_TEXT:
        raise ValueError("Размер определения превышает 2 МБ")
    return raw.decode("utf-8-sig")


def _field(meta, key):
    value = meta.get(key)
    return str(value).strip() if isinstance(value, (str, int, float)) else ""


def _default_model(root):
    # Read only model identifiers. Never return the config or its credentials.
    for name in ("config.toml", "settings.json", "opencode.json"):
        try:
            raw = _read(root / name)
            cfg = tomllib.loads(raw) if name.endswith(".toml") else json.loads(raw)
            if isinstance(cfg, dict):
                if isinstance(cfg.get("model"), dict):
                    return _field(cfg["model"], "name")
                model = _field(cfg, "model") or _field(cfg, "default_model")
                if model:
                    return model
        except (ValueError, OSError):
            continue
    return ""


def _markdown(text):
    """Read scalar front matter and block descriptions without executing YAML."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None:
        return {}, text
    meta = {}
    for i in range(1, end):
        match = re.fullmatch(r"([\w-]+):\s*(.*)", lines[i])
        if not match:
            continue
        key, value = match.groups()
        if value in ("|", ">", "|-", ">-", "|+", ">+"):
            parts = []
            for part in lines[i + 1 : end]:
                if part and not part[0].isspace():
                    break
                parts.append(part.strip())
            value = ("\n" if value.startswith("|") else " ").join(parts)
        elif value.startswith('"') and value.endswith('"'):
            try:
                value = json.loads(value)
            except ValueError:
                value = value[1:-1]
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1].replace("''", "'")
        meta[key] = value
    return meta, "\n".join(lines[end + 1 :]).strip()


@dataclass(frozen=True)
class Definition:
    source: str
    root: Path
    category: str
    path: Path
    disabled: bool
    protected: str = ""

    @property
    def kind(self):
        return "skill" if self.category == "skills" else "agent"

    @property
    def key(self):
        return hashlib.sha256(os.fsencode(self.path)).hexdigest()[:24]

    @property
    def destination(self):
        base = self.root if self.disabled else self.root / DISABLED
        return base / self.category / self.path.name

    def describe(self, default, detail=False):
        file = self.path / "SKILL.md" if self.kind == "skill" else self.path
        raw = _read(file)
        if file.suffix.lower() == ".toml":
            meta = tomllib.loads(raw)
            text = (
                _field(meta, "developer_instructions")
                or _field(meta, "instructions")
                or _field(meta, "prompt")
            )
        else:
            meta, text = _markdown(raw)
        model = _field(meta, "model")
        inherited = not model or model.lower() == "inherit"
        if inherited:
            model = default if self.kind == "agent" else ""
        entry = dict(
            id=self.key,
            kind=self.kind,
            source=self.source,
            disabled=self.disabled,
            name=_field(meta, "name") or (self.path.name if self.kind == "skill" else self.path.stem),
            description=_field(meta, "description") or _field(meta, "whenToUse"),
            version=_field(meta, "version"),
            model=model,
            inherited=inherited,
            digest=hashlib.sha256(text.strip().encode()).hexdigest() if text.strip() else "",
            effort=_field(meta, "model_reasoning_effort"),
            protected=self.protected,
        )
        if detail:
            entry.update(
                path=str(self.path), file=str(file), text=text, destination=str(self.destination)
            )
            if not self.protected:
                try:
                    info = snapshot(self.path)
                    entry.update(revision=info["fingerprint"], size=info["size"])
                except (ValueError, OSError) as exc:
                    entry["protected"] = str(exc)
        return entry


class Library:
    def __init__(self, adapters, home=None):
        home = home or Path.home()
        self.roots = {a.name: a.root for a in adapters if a.name in SOURCES}
        if "opencode" in self.roots and self.roots["opencode"] == home / ".local/share/opencode":
            self.roots["opencode"] = (
                Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / "opencode"
            )
        self.roots["shared"] = home / ".agents"

    def _entries(self):
        for source, root in self.roots.items():
            for disabled in (False, True):
                base = root / DISABLED if disabled else root
                for category in ("skills", "agents", "agent"):
                    if category == "agent" and source != "opencode":
                        continue
                    directory = base / category
                    if not directory.is_dir() or unsafe_path(directory):
                        continue
                    for path in directory.iterdir():
                        if path.name.startswith(".") or path.is_symlink():
                            continue
                        if category == "skills":
                            if not (path / "SKILL.md").is_file():
                                continue
                        elif path.suffix.lower() not in (".md", ".toml") or not path.is_file():
                            continue
                        yield Definition(source, root, category, path, disabled)
            if source == "codex":
                for file in root.glob("skills/.system/*/SKILL.md"):
                    yield Definition(source, root, "skills", file.parent, False, "Системный навык")
                for file in root.glob("plugins/cache/*/*/*/skills/*/SKILL.md"):
                    plugin = file.parents[3].name
                    version = file.parents[2].name
                    yield Definition(
                        source, root, "skills", file.parent, False, f"Кеш плагина {plugin} · {version}"
                    )

    def listing(self):
        defaults = {
            source: _default_model(root) for source, root in self.roots.items() if source != "shared"
        }
        items = []
        warnings = []
        for entry in self._entries():
            try:
                items.append(entry.describe(defaults.get(entry.source, "")))
            except (ValueError, OSError) as exc:
                warnings.append(f"{entry.path.name} — {exc}")
        return {
            "items": sorted(items, key=lambda i: (i["name"].casefold(), i["source"])),
            "warnings": warnings,
        }

    def find(self, key):
        for entry in self._entries():
            if entry.key == key:
                return entry
        raise ValueError("Определение не найдено. Обновите список.")

    def detail(self, key):
        entry = self.find(key)
        return entry.describe(_default_model(entry.root) if entry.kind == "agent" else "", True)

    def edit(self, key, revision, text):
        entry = self.find(key)
        file = entry.path / "SKILL.md" if entry.kind == "skill" else entry.path
        if entry.protected or unsafe_path(file) or not text.strip():
            raise ValueError("Недопустимое изменение инструкции")
        raw = _read(file)
        if file.suffix.lower() == ".toml":
            meta = tomllib.loads(raw)
            field = next(
                (k for k in ("developer_instructions", "instructions", "prompt") if _field(meta, k)),
                None,
            )
            if not field or not isinstance(meta[field], str):
                raise ValueError("Не найдено текстовое поле инструкции")
            start = re.search(r"(?m)^[ \t]*" + field + r"[ \t]*=", raw)
            if not start:
                raise ValueError("Неподдерживаемая запись TOML")
            meta[field] = text
            value_start = start.end()
            literal = raw[value_start:].lstrip(" \t")
            quote = literal[0]
            delimiter = quote * 3 if literal.startswith(quote * 3) else quote
            cursor = len(raw) - len(literal) + len(delimiter)
            while cursor < len(raw):
                if quote == '"' and raw[cursor] == "\\":
                    cursor += 2
                elif raw.startswith(delimiter, cursor):
                    cursor += len(delimiter)
                    if len(delimiter) == 3:
                        while cursor < len(raw) and raw[cursor] == quote:
                            cursor += 1
                    break
                else:
                    cursor += 1
            updated = raw[:value_start] + " " + json.dumps(text, ensure_ascii=False) + raw[cursor:]
            if tomllib.loads(updated) != meta:
                raise ValueError("Не удалось сохранить остальные поля TOML")
        else:
            header = re.match(r"\A[^\S\n]*---[^\S\n]*\n.*?^---[^\S\n]*(?:\n|\Z)", raw, re.M | re.S)
            if raw.lstrip().startswith("---") and not header:
                raise ValueError("Не удалось прочитать заголовок Markdown")
            updated = (header.group().rstrip() + "\n\n" if header else "") + text.rstrip() + "\n"
            if _markdown(updated)[0] != _markdown(raw)[0]:
                raise ValueError("Редактируйте только текст инструкции")
        if len(updated.encode()) > MAX_TEXT:
            raise ValueError("Размер определения превышает 2 МБ")

        def verify():
            if (
                unsafe_path(file)
                or snapshot(entry.path)["fingerprint"] != revision
                or _read(file) != raw
            ):
                raise ValueError("Файл изменился. Откройте карточку заново.")

        verify()
        directory = entry.root / ".asc-backups"
        directory.mkdir(mode=0o700, exist_ok=True)
        if unsafe_path(directory):
            raise ValueError("Небезопасный каталог резервных копий")
        backup = directory / (uuid.uuid4().hex + "-" + file.name + ".bak")
        with backup.open("xb") as stream:
            stream.write(file.read_bytes())
        with tempfile.NamedTemporaryFile(
            dir=file.parent.parent if entry.kind == "skill" else file.parent, delete=False
        ) as stream:
            temp = Path(stream.name)
        try:
            temp.write_bytes(updated.encode())
            verify()
            os.replace(temp, file)
        finally:
            temp.unlink(missing_ok=True)
        return {"backup": str(backup)}

    def change(self, key, action, revision):
        entry = self.find(key)
        if entry.protected or unsafe_path(entry.path):
            raise ValueError("Объект доступен только для чтения")
        info = snapshot(entry.path)
        if info["fingerprint"] != revision:
            raise ValueError("Файлы изменились. Откройте карточку заново.")

        def check():
            if unsafe_path(entry.path) or snapshot(entry.path)["fingerprint"] != revision:
                raise ValueError("Объект изменился")

        if action == "trash":
            if os.name == "nt" and send2trash.__module__.endswith(".legacy"):
                raise ValueError("Для корзины установите pywin32")
            remove(info, send2trash, check)
            return {"action": action, "id": key}
        if action != ("enable" if entry.disabled else "disable"):
            raise ValueError("Действие недоступно")
        target = entry.destination
        for directory in (target.parent.parent, target.parent):
            directory.mkdir(mode=0o700, exist_ok=True)
            if unsafe_path(directory):
                raise ValueError("Небезопасный каталог назначения")
        if target.exists() or target.is_symlink():
            raise ValueError("Имя уже занято. Существующий объект сохранён.")
        if os.name == "nt":
            with _windows_parents(entry.path), _windows_parents(target):
                check()
                entry.path.rename(target)
        else:
            with (
                _directory_fd(entry.path.parent.resolve()) as src,
                _directory_fd(target.parent.resolve()) as dst,
            ):
                check()
                _verify(os.stat(entry.path.name, dir_fd=src, follow_symlinks=False), info)
                _restore(src, dst, entry.path.name)
        return {"action": action, "id": hashlib.sha256(os.fsencode(target)).hexdigest()[:24]}
