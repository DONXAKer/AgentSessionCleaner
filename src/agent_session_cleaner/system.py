"""Platform-specific locations, process discovery and filesystem boundaries."""

import json
import os
import stat
import subprocess
import sys
import tempfile
from functools import cache
from pathlib import Path


def data_dir():
    try:
        from platformdirs import user_data_path

        return user_data_path("AgentSessionCleaner", appauthor=False)
    except ImportError:
        if os.name == "nt":
            base = Path(os.getenv("LOCALAPPDATA", Path.home() / "AppData/Local"))
        elif sys.platform == "darwin":
            base = Path.home() / "Library/Application Support"
        else:
            base = Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local/share"))
        return base / "AgentSessionCleaner"


def database_path():
    legacy = Path.cwd() / ".agent-session-cleaner/cleaner.db"
    return legacy if legacy.is_file() else data_dir() / "cleaner.db"


def _process_lines(rows, windows):
    # A frozen onefile parent waits for this child with the same executable.
    result = set()
    for pid, name, executable, command in rows:
        if pid == os.getpid():
            continue
        if (
            getattr(sys, "frozen", False)
            and pid == os.getppid()
            and executable
            and os.path.normcase(executable) == os.path.normcase(sys.executable)
        ):
            continue
        if command:
            result.add(command)
        elif windows:
            # Agents also run as Node/Bun scripts. Ignore unrelated protected
            # services (e.g. System), but fail closed on an opaque agent host.
            stem = Path(name or executable or "").stem.casefold()
            if stem in {
                "codex",
                "claude",
                "kimi",
                "gemini",
                "node",
                "bun",
                "deno",
                "kimi-cli",
                "codex-cli",
                "claude-code",
            }:
                raise RuntimeError(f"Недоступна командная строка {stem} (PID {pid})")
    return result


def process_session_ids() -> set[str]:
    try:
        import psutil
    except ImportError:
        if os.name == "nt":
            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                "Get-CimInstance Win32_Process -ErrorAction Stop | "
                "Select-Object ProcessId,Name,ExecutablePath,CommandLine | ConvertTo-Json -Compress",
            ]
        else:
            cmd = ["ps", "-axww", "-o", "pid=,command="]
        try:
            output = subprocess.run(
                cmd, capture_output=True, timeout=10, check=True, encoding="utf-8", errors="replace"
            ).stdout
            if os.name == "nt":
                rows = [
                    (p["ProcessId"], p["Name"], p["ExecutablePath"], p["CommandLine"])
                    for p in json.loads(output)
                ]
            else:
                rows = [
                    (int(line.split(None, 1)[0]), None, None, line.split(None, 1)[1])
                    for line in output.splitlines()
                    if len(line.split(None, 1)) == 2
                ]
            if not rows:
                raise RuntimeError("Пустой список процессов")
            return _process_lines(rows, os.name == "nt")
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
            raise RuntimeError("Не удалось проверить активные процессы") from exc
    try:
        return _process_lines(
            (
                (p.pid, p.info["name"], p.info["exe"], " ".join(p.info["cmdline"] or []))
                for p in psutil.process_iter(["name", "exe", "cmdline"])
            ),
            os.name == "nt",
        )
    except (OSError, psutil.Error) as exc:
        raise RuntimeError("Не удалось проверить активные процессы") from exc


@cache
def temp_roots():
    roots = [tempfile.gettempdir()]
    if os.name == "nt":
        roots += [os.getenv("TEMP"), os.getenv("TMP")]
    else:
        roots += ["/tmp", "/private/tmp", "/var/tmp"]
    return {
        Path(p).resolve()
        for p in roots
        if p and Path(p).is_absolute() and Path(p).resolve() != Path(Path(p).anchor)
    }


def linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def unsafe_path(path):
    if not path.is_absolute() or ".." in path.parts or str(path).startswith(("\\\\", "//")):
        return True
    if os.name == "nt":
        from ctypes import windll

        if windll.kernel32.GetDriveTypeW(path.anchor) != 3:  # DRIVE_FIXED
            return True
    if os.name == "nt" and any(":" in s or s.endswith((" ", ".")) for s in path.parts[1:]):
        return True
    for part in (path, *path.parents):
        if linked(part.lstat()):
            # macOS aliases for the OS-owned temporary roots.
            if (
                sys.platform == "darwin"
                and part in (Path("/tmp"), Path("/var"), Path("/etc"))
                and part.resolve() == Path("/private") / part.name
                and part != path
            ):
                continue
            return True
    return False


def canonical(path):
    try:
        return Path(path).resolve()
    except (OSError, ValueError, RuntimeError):
        return Path(path).absolute()


def system_path(path):
    if path == Path(path.anchor):
        return True
    names = (
        "/System",
        "/usr",
        "/bin",
        "/sbin",
        "/etc",
        "/var",
        "/private",
        "/opt",
        "/Library",
        "/Applications",
        "/dev",
        "/proc",
        "/sys",
        "/boot",
        "/run",
    )
    if os.name == "nt":
        names = [
            os.getenv(k) for k in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")
        ]
    return any(path.is_relative_to(Path(p).resolve()) for p in names if p)
