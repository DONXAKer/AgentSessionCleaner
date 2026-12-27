"""Cross-process locks. The OS releases ownership even after an abnormal exit."""

import os
from contextlib import contextmanager


class Busy(RuntimeError):
    pass


@contextmanager
def file_lock(path, *, wait=True):
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise Busy(str(path)) from exc
        except PermissionError as exc:
            if os.name != "nt":
                raise
            raise Busy(str(path)) from exc
        yield
    finally:
        os.close(fd)
