"""Optional Windows controls for the local web server."""

import ctypes
import os
import threading
import webbrowser
from contextlib import contextmanager
from logging import Formatter, getLogger, INFO
from logging.handlers import RotatingFileHandler

from . import __version__


@contextmanager
def tray(db, server, url, enabled):
    if os.name != "nt" or not enabled:
        yield
        return
    log = getLogger("asc.desktop")
    log.setLevel(INFO)
    handler = RotatingFileHandler(
        db.path.with_name("desktop.log"), maxBytes=256000, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(Formatter("%(asctime)s %(message)s"))
    log.addHandler(handler)
    log.info("Started %s", __version__)
    icon = None
    stopped = threading.Event()
    try:
        try:
            from PIL import Image, ImageDraw
            from pystray import Icon, Menu, MenuItem

            image = Image.new("RGB", (64, 64), "#15513c")
            draw = ImageDraw.Draw(image)
            for y, width in ((14, 40), (29, 30), (44, 20)):
                draw.rectangle((12, y, 12 + width, y + 6), fill="#ffffff")
            kernel = ctypes.windll.kernel32
            kernel.GetConsoleWindow.restype = ctypes.c_void_p
            hwnd = kernel.GetConsoleWindow()
            processes = (ctypes.c_ulong * 2)()
            own_console = hwnd and kernel.GetConsoleProcessList(processes, 2) == 1

            def visible(show):
                if own_console:
                    ctypes.windll.user32.ShowWindow(ctypes.c_void_p(hwnd), 5 if show else 0)

            def restore():
                visible(True)
                webbrowser.open(url)

            def close():
                server.should_exit = True

            def status():
                previous = None
                while not stopped.wait(2):
                    scan = db.latest_scan() or {}
                    agents = scan.get("progress", {}).get("agents", {}).values()
                    label = scan.get("status", "ready")
                    if label == "running":
                        label = (
                            f"{sum(a['processed'] for a in agents)} / {sum(a['found'] for a in agents)}"
                        )
                    if label != previous:
                        icon.title = f"Agent Session Cleaner {__version__} · {label}"
                        log.info("Scan %s", label)
                        previous = label

            icon = Icon(
                "asc",
                image,
                "Agent Session Cleaner " + __version__,
                Menu(
                    MenuItem("Открыть", restore, default=True),
                    MenuItem("Скрыть консоль", lambda: visible(False), enabled=bool(own_console)),
                    MenuItem("Диагностика", lambda: os.startfile(str(handler.baseFilename))),
                    MenuItem("Завершить", close),
                ),
            )
            icon.run_detached()
            threading.Thread(target=status, daemon=True).start()
        except (ImportError, OSError, RuntimeError) as exc:
            log.warning("Tray unavailable: %s", type(exc).__name__)
        yield
    finally:
        stopped.set()
        if icon:
            visible(True)
            icon.stop()
        log.info("Stopped")
        log.removeHandler(handler)
        handler.close()
