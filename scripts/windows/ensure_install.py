"""Install the exact Windows bundle, including rebuilds of the same version."""

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import subprocess
import sys
import sysconfig
from zipfile import ZipFile


def installed(wheel):
    try:
        if version("agent-session-cleaner") != wheel.name.split("-")[1]:
            return False
    except PackageNotFoundError:
        return False
    scripts = Path(sysconfig.get_path("scripts"))
    if not (scripts / ("asc.exe" if sys.platform == "win32" else "asc")).is_file():
        return False
    site = Path(sysconfig.get_path("purelib"))
    with ZipFile(wheel) as archive:
        for name in archive.namelist():
            if name.startswith("agent_session_cleaner/") and not name.endswith("/"):
                path = site / name
                if not path.is_file() or path.read_bytes() != archive.read(name):
                    return False
    return True


def main():
    if sys.prefix == sys.base_prefix:
        sys.exit("Run Start.cmd to install into the application environment.")
    root = Path(__file__).resolve().parent
    requirements = root / "requirements-windows.txt"
    # An older wheel may still be present after extracting over a prior release.
    (filename,) = [
        line
        for line in requirements.read_text(encoding="utf-8").splitlines()
        if line.startswith("./agent_session_cleaner-") and line.endswith(".whl")
    ]
    wheel = root / filename
    if installed(wheel):
        return
    print("Installing", wheel.name, flush=True)
    pip = [sys.executable, "-m", "pip", "--disable-pip-version-check", "install"]
    subprocess.run([*pip, "-r", requirements.name], cwd=root, check=True)
    if not installed(wheel):
        # pip skips a local wheel when the installed version is identical.
        subprocess.run(
            [*pip, "--no-index", "--no-deps", "--force-reinstall", wheel.name], cwd=root, check=True
        )
    if not installed(wheel):
        sys.exit("Installed files do not match the bundle. Close all running copies and retry.")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Installation failed (pip exit code {exc.returncode}). See the error above.")
    except OSError as exc:
        sys.exit(f"Cannot access installation files: {exc}")
