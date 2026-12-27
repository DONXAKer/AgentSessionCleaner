from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import stat
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .adapters.base import path_size, timestamp_ms
from .db import Database
from .models import Candidate, Session
from .shell_paths import operands
from .shell_paths import segments as _shell_segments
from .system import temp_roots as temporary_roots

SHELL_TOOLS = {
    "bash",
    "powershell",
    "cmd",
    "shell",
    "exec_command",
    "run_shell_command",
    "run_shell",
    "shell_command",
    "terminal",
    "local_shell",
}
DIRECTORY_TOOLS = {"mkdir", "create_directory", "create_dir"}
FILE_TOOLS = {
    "write",
    "write_file",
    "create_file",
    "edit",
    "multi_edit",
    "replace",
    "notebook_edit",
}
PATCH_TOOLS = {"apply_patch", "applypatch"}
RECOGNIZED_TOOLS = SHELL_TOOLS | DIRECTORY_TOOLS | FILE_TOOLS | PATCH_TOOLS | {"exec"}
PATH_KEYS = ("path", "file_path", "filePath", "filepath", "target_file", "notebook_path")
COMMAND_KEYS = ("command", "cmd", "script")


def _compact_input(value: Any) -> Any:
    if isinstance(value, str):
        return value[:20_000]
    if not isinstance(value, dict):
        return value
    result = {}
    for key in (*PATH_KEYS, *COMMAND_KEYS, "workdir", "cwd", "input", "patch"):
        if key in value:
            item = value[key]
            result[key] = item[:20_000] if isinstance(item, str) else item
    return result


@dataclass(frozen=True)
class JsLiteral:
    quote: str
    raw: str
    body: str


def _parse_js_literal(source: str, start: int) -> tuple[JsLiteral | None, int]:
    while start < len(source) and source[start].isspace():
        start += 1
    if start >= len(source) or source[start] not in "'\"`":
        return None, start
    quote = source[start]
    index = start + 1
    body_start = index
    while index < len(source):
        if source[index] == "\\":
            index += 2
            continue
        if source[index] == quote:
            return JsLiteral(quote, source[start : index + 1], source[body_start:index]), index + 1
        index += 1
    return None, len(source)


def _js_literals(source: str) -> Iterator[JsLiteral]:
    index = 0
    while index < len(source):
        if source[index] not in "'\"`":
            index += 1
            continue
        literal, next_index = _parse_js_literal(source, index)
        if literal is None:
            break
        yield literal
        index = next_index


def _decode_js_string(literal: JsLiteral) -> str:
    if literal.quote == "`":
        return re.sub(r"\\([`$\\])", r"\1", literal.body)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ast.literal_eval(literal.raw)
    except (SyntaxError, ValueError):
        return literal.body


def _exec_calls(source: str) -> Iterator[dict[str, Any]]:
    seen = set()
    object_pattern = re.compile(r"tools\.exec_command\s*\(\s*\{(?P<body>.*?)\}\s*\)", re.DOTALL)
    for object_match in object_pattern.finditer(source):
        body = object_match.group("body")
        command_match = re.search(r"(?:cmd|command)\s*:\s*", body)
        if not command_match:
            continue
        literal, _ = _parse_js_literal(body, command_match.end())
        if not literal:
            continue
        command = _decode_js_string(literal)
        args = {"cmd": command[:20_000]}
        workdir_match = re.search(r"workdir\s*:\s*", body)
        if workdir_match:
            workdir_literal, _ = _parse_js_literal(body, workdir_match.end())
            if workdir_literal:
                args["workdir"] = _decode_js_string(workdir_literal)
        if re.search(r"(?:^|[\n;&|])\s*mkdir\s", command):
            seen.add(command)
            yield {"tool": "exec_command", "args": args}
        if "*** Add File:" in command:
            seen.add(command)
            yield {"tool": "apply_patch", "args": command[:20_000]}
    for literal in _js_literals(source):
        command = _decode_js_string(literal)
        if command in seen:
            continue
        if re.search(r"(?:^|[\n;&|])\s*mkdir\s", command):
            seen.add(command)
            yield {"tool": "exec_command", "args": {"cmd": command[:20_000]}}
        if "*** Add File:" in command:
            seen.add(command)
            yield {"tool": "apply_patch", "args": command[:20_000]}


def _walk_calls(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        name = value.get("name") or value.get("tool_name") or value.get("toolName")
        normalized = str(name).lower() if name else ""
        if normalized in RECOGNIZED_TOOLS:
            arguments = None
            for key in ("args", "arguments", "input", "parameters", "params"):
                if key in value:
                    arguments = value[key]
                    break
            if arguments is not None:
                if isinstance(arguments, str) and normalized not in PATCH_TOOLS | {"exec"}:
                    try:
                        arguments = json.loads(arguments)
                    except json.JSONDecodeError:
                        pass
                call = {"tool": str(name), "args": _compact_input(arguments)}
                result = value.get("result")
                if (
                    normalized in DIRECTORY_TOOLS
                    and isinstance(result, dict)
                    and result.get("created") is True
                    and not value.get("error")
                ):
                    call["created"] = True
                yield call
                if normalized == "exec" and isinstance(arguments, str):
                    yield from _exec_calls(arguments[:100_000])
        for child in value.values():
            yield from _walk_calls(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_calls(child)


def extract_calls(record: dict[str, Any], source: str, line: int) -> list[dict[str, Any]]:
    timestamp = timestamp_ms(record.get("timestamp") or record.get("time") or record.get("created_at"))
    calls = []
    for call in _walk_calls(record):
        call.update({"kind": "tool", "source": source, "line": line, "timestamp": timestamp})
        calls.append(call)
    return calls


class EventExtractor:
    def __init__(self, db: Database):
        self.db = db
        self.cache_enabled = db.settings().get("cache_enabled", True)

    def extract(self, path_value: str, *, refresh=False) -> list[dict[str, Any]]:
        path = Path(path_value)
        try:
            metadata = path.stat()
        except OSError as exc:
            return [{"kind": "warning", "source": path_value, "line": 0, "warning": str(exc)}]
        cached = self.db.get_file_events(path_value) if self.cache_enabled and not refresh else None
        if (
            cached
            and (path.suffix != ".jsonl" or cached.get("prefix_digest"))
            and cached["inode"] == metadata.st_ino
            and cached["size"] == metadata.st_size
            and cached["mtime_ns"] == metadata.st_mtime_ns
        ):
            return cached["events"]
        if path.suffix == ".jsonl":
            return self._extract_jsonl(path, metadata, cached)
        return self._extract_json(path, metadata)

    def _extract_json(self, path: Path, metadata: os.stat_result) -> list[dict[str, Any]]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            events = extract_calls(value, str(path), 1) if isinstance(value, dict) else []
        except (OSError, json.JSONDecodeError) as exc:
            events = [{"kind": "warning", "source": str(path), "line": 1, "warning": str(exc)}]
        if not self.cache_enabled:
            return events
        self.db.save_file_events(
            str(path),
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_size,
            1,
            events,
        )
        return events

    def _extract_jsonl(
        self, path: Path, metadata: os.stat_result, cached: dict[str, Any] | None
    ) -> list[dict[str, Any]]:
        digest = hashlib.sha256()
        events, offset, line_number = [], 0, 0
        try:
            with path.open("rb") as source:
                if (
                    cached
                    and cached.get("prefix_digest")
                    and cached["inode"] == metadata.st_ino
                    and 0 < cached["byte_offset"] <= cached["size"] < metadata.st_size
                ):
                    remaining = cached["byte_offset"]
                    while remaining:
                        block = source.read(min(remaining, 1024 * 1024))
                        if not block:
                            break
                        remaining -= len(block)
                        digest.update(block)
                    if (
                        not remaining
                        and digest.hexdigest() == cached["prefix_digest"]
                        and block.endswith(b"\n")
                    ):
                        events = list(cached["events"])
                        offset = cached["byte_offset"]
                        line_number = cached["line_count"]
                    else:
                        source.seek(0)
                        digest = hashlib.sha256()
                while True:
                    line_start = source.tell()
                    raw = source.readline()
                    if not raw:
                        break
                    line_number += 1
                    complete = raw.endswith(b"\n")
                    try:
                        record = json.loads(raw.decode("utf-8"))
                        if not isinstance(record, dict):
                            raise ValueError("запись JSONL не является объектом")
                        events.extend(extract_calls(record, str(path), line_number))
                        offset = source.tell()
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                        if complete:
                            events.append(
                                {
                                    "kind": "warning",
                                    "source": str(path),
                                    "line": line_number,
                                    "warning": f"Ошибка разбора: {exc}",
                                }
                            )
                            offset = source.tell()
                        else:
                            line_number -= 1
                            offset = line_start
                            break
                    digest.update(raw)
        except OSError as exc:
            events.append({"kind": "warning", "source": str(path), "line": 0, "warning": str(exc)})
            return events
        final_stat = path.stat()
        if not self.cache_enabled or (metadata.st_ino, metadata.st_size, metadata.st_mtime_ns) != (
            final_stat.st_ino,
            final_stat.st_size,
            final_stat.st_mtime_ns,
        ):
            return events
        self.db.save_file_events(
            str(path),
            final_stat.st_ino,
            final_stat.st_size,
            final_stat.st_mtime_ns,
            offset,
            line_number,
            events,
            digest.hexdigest(),
        )
        return events


def _absolute_path(value: str, cwd: str) -> str | None:
    if not value or "\x00" in value or "\n" in value:
        return None
    value = os.path.expanduser(value)
    if os.name == "nt" and (value.startswith(("\\\\", "//")) or "%" in value):
        return None
    if "$" in value or "`" in value:
        return None
    if not os.path.isabs(value):
        if not cwd:
            return None
        value = os.path.join(cwd, value)
    return os.path.abspath(value)


def _command(args: Any) -> tuple[str, str]:
    if isinstance(args, str):
        return args, ""
    if not isinstance(args, dict):
        return "", ""
    command = next((args[key] for key in COMMAND_KEYS if isinstance(args.get(key), str)), "")
    if not command:
        command_list = next((args[key] for key in COMMAND_KEYS if isinstance(args.get(key), list)), [])
        if all(isinstance(item, str) for item in command_list):
            command = shlex.join(command_list)
    cwd = next((args[key] for key in ("workdir", "cwd") if isinstance(args.get(key), str)), "")
    return command, cwd


def _file_path(args: Any) -> str | None:
    if not isinstance(args, dict):
        return None
    return next((args[key] for key in PATH_KEYS if isinstance(args.get(key), str)), None)


def _evidence(event: dict[str, Any], detail: str) -> dict[str, Any]:
    return {
        "source": event["source"],
        "line": event["line"],
        "timestamp": event.get("timestamp"),
        "tool": event["tool"],
        "detail": detail[:400],
    }


def _add_candidate(
    candidates: dict[str, Candidate],
    session: Session,
    path: str,
    confidence: str,
    evidence: dict[str, Any],
    path_cache: dict[str, tuple[bool, bool, int, int | None, int | None]],
) -> None:
    protected_roots = {os.path.abspath(root) for root in session.workspace_roots if root}
    protected_roots.add(os.path.expanduser("~"))
    candidate_path = Path(path)
    service_cwd = Path.cwd()
    temp_roots = temporary_roots()
    agent_roots = {Path.home() / name for name in (".kimi-code", ".codex", ".claude", ".gemini")}
    if (
        path == "/"
        or path in protected_roots
        or candidate_path in temp_roots
        or candidate_path in agent_roots
        or service_cwd.is_relative_to(candidate_path)
    ):
        return
    candidate = candidates.get(path)
    if candidate is None:
        if path in path_cache:
            exists, is_dir, size, mtime_ns, inode = path_cache[path]
        else:
            try:
                metadata = os.lstat(path)
                exists = True
                is_dir = stat.S_ISDIR(metadata.st_mode)
                size = path_size(Path(path), session.size_warning) if is_dir else metadata.st_size
                mtime_ns = metadata.st_mtime_ns
                inode = metadata.st_ino
            except OSError as exc:
                if not isinstance(exc, FileNotFoundError):
                    session.size_warning(exc)
                exists = is_dir = False
                size = 0
                mtime_ns = inode = None
            path_cache[path] = (exists, is_dir, size, mtime_ns, inode)
        candidate = Candidate(
            session_uid=session.uid,
            path=path,
            confidence=confidence,
            exists=exists,
            is_dir=is_dir,
            size=size,
            mtime_ns=mtime_ns,
            inode=inode,
        )
        candidates[path] = candidate
    if confidence == "created" or (confidence == "command" and candidate.confidence == "inferred"):
        candidate.confidence = confidence
    identity = (evidence["source"], evidence["line"], evidence["tool"], evidence["detail"])
    if not any(
        (item["source"], item["line"], item["tool"], item["detail"]) == identity
        for item in candidate.evidence
    ):
        candidate.evidence.append(evidence)


def _infer_file_parents(
    candidates: dict[str, Candidate],
    session: Session,
    file_path: str,
    event: dict[str, Any],
    detail: str,
    path_cache: dict[str, tuple[bool, bool, int, int | None, int | None]],
) -> None:
    parent = Path(file_path).parent
    roots = [Path(os.path.abspath(root)) for root in session.workspace_roots if root]
    allowed_root = next((root for root in roots if parent.is_relative_to(root) and parent != root), None)
    stop = allowed_root if allowed_root else parent.parent
    while parent != stop and str(parent) not in {"/", str(Path.home())}:
        _add_candidate(
            candidates, session, str(parent), "inferred", _evidence(event, detail), path_cache
        )
        if allowed_root is None or parent == allowed_root:
            break
        parent = parent.parent


def build_candidates(
    session: Session,
    events: list[dict[str, Any]],
    path_cache: dict[str, tuple[bool, bool, int, int | None, int | None]] | None = None,
) -> list[Candidate]:
    candidates: dict[str, Candidate] = {}
    path_cache = path_cache if path_cache is not None else {}
    warnings = []
    for event in events:
        if event.get("kind") == "warning":
            warnings.append(f"{Path(event['source']).name}:{event['line']} {event['warning']}")
            continue
        name = event["tool"].lower()
        args = event.get("args")
        if name in DIRECTORY_TOOLS:
            value = _file_path(args)
            path = _absolute_path(value, session.cwd) if value else None
            if path:
                _add_candidate(
                    candidates,
                    session,
                    path,
                    "created" if event.get("created") else "command",
                    _evidence(event, str(args)),
                    path_cache,
                )
        elif name in FILE_TOOLS:
            value = _file_path(args)
            path = _absolute_path(value, session.cwd) if value else None
            if path:
                _infer_file_parents(candidates, session, path, event, str(args), path_cache)
        elif name in PATCH_TOOLS:
            patch = args.get("input", args.get("patch")) if isinstance(args, dict) else args
            if not isinstance(patch, str):
                warnings.append(
                    f"{Path(event['source']).name}:{event['line']} неверные аргументы {name}"
                )
                continue
            for line in patch.splitlines():
                if line.startswith("*** Add File:"):
                    value = line.split(":", 1)[1].strip()
                    path = _absolute_path(value, session.cwd)
                    if path:
                        _infer_file_parents(candidates, session, path, event, line, path_cache)
        elif name in SHELL_TOOLS:
            command, command_cwd = _command(args)
            current_cwd = command_cwd or session.cwd
            segments = _shell_segments(command, name in ("powershell", "cmd"))
            if not segments and command:
                warnings.append(f"{Path(event['source']).name}:{event['line']} не разобрана команда")
            for segment in segments:
                if segment[0].lower() not in ("cd", "set-location", "md", "mkdir", "new-item"):
                    continue
                try:
                    changing, values = operands(segment, name)
                    for value in values:
                        path = _absolute_path(value, current_cwd)
                        if not path:
                            raise ValueError
                        if changing:
                            current_cwd = path
                        else:
                            _add_candidate(
                                candidates,
                                session,
                                path,
                                "command",
                                _evidence(event, " ".join(segment)),
                                path_cache,
                            )
                except ValueError:
                    warnings.append(
                        f"{Path(event['source']).name}:{event['line']} пропущена неоднозначная команда {segment[0]}"
                    )
                    if segment[0].lower() in ("cd", "set-location"):
                        break
    if warnings:
        suffix = "\n".join(warnings[:20])
        session.error = f"{session.error}\n{suffix}" if session.error else suffix
    return list(candidates.values())
