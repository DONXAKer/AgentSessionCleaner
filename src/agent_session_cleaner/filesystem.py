"""Pin parent directories across validation and mutation."""

import os
import shutil
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .system import linked


@contextmanager
def _directory_fd(path):
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _windows_parents(path):
    # Opening each component without FILE_SHARE_DELETE pins the whole chain.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    with ExitStack() as stack:
        for folder in reversed(path.parents):
            if folder == Path(path.anchor):
                continue
            # OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT
            handle = create(str(folder), 0, 3, None, 3, 0x02200000, None)
            if handle == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            stack.callback(kernel.CloseHandle, handle)
            if linked(folder.lstat()):
                raise ValueError(f"Недопустимая ссылка: {folder}")
        yield


def identity(info):
    return [info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_size]


def _verify(info, item):
    if linked(info) or identity(info) != item.get("identity"):
        raise ValueError("Объект изменился после предпросмотра")


def _restore(stage_fd, parent, name):
    """Rollback must not replace a new object created at the original name."""
    import ctypes
    import sys

    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flags = libc.renameatx_np, 4  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        rename, flags = libc.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise OSError("Недоступен безопасный возврат объекта")
    encoded = os.fsencode(name)
    if rename(stage_fd, encoded, parent, encoded, flags) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), name)


def remove(item, trash, validate):
    path = Path(item["resolved"])
    if os.name == "nt":
        with _windows_parents(path):
            _verify(path.lstat(), item)
            validate()
            _verify(path.lstat(), item)
            if trash:
                trash(str(path))
            elif stat.S_ISDIR(item["identity"][2]):
                shutil.rmtree(path)
            else:
                path.unlink()
        return

    with _directory_fd(path.parent) as parent:
        _verify(os.stat(path.name, dir_fd=parent, follow_symlinks=False), item)
        validate()
        # Isolate the checked leaf before calling path-based trash backends.
        # Never auto-remove a staging directory containing user data.
        base = Path(tempfile.gettempdir()).resolve()
        if item["identity"][0] != base.stat().st_dev:
            if trash:
                raise ValueError("Корзина недоступна на другом томе")
            base = path.parent
        stage = Path(tempfile.mkdtemp(prefix=".asc-", dir=base))
        try:
            with _directory_fd(stage) as stage_fd:
                _verify(os.stat(path.name, dir_fd=parent, follow_symlinks=False), item)
                os.rename(path.name, path.name, src_dir_fd=parent, dst_dir_fd=stage_fd)
                try:
                    current = os.stat(path.name, dir_fd=stage_fd, follow_symlinks=False)
                    _verify(current, item)
                    if trash:
                        trash(str(stage / path.name))
                    elif stat.S_ISDIR(current.st_mode):
                        if not shutil.rmtree.avoids_symlink_attacks:
                            raise ValueError("Нет поддержки безопасного удаления каталога")
                        shutil.rmtree(path.name, dir_fd=stage_fd)
                    else:
                        os.unlink(path.name, dir_fd=stage_fd)
                finally:
                    try:
                        os.stat(path.name, dir_fd=stage_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        _restore(stage_fd, parent, path.name)
        finally:
            try:
                stage.rmdir()
            except OSError as exc:
                raise OSError(f"Проверьте оставшиеся данные в {stage}") from exc
