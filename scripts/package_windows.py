"""Bundle the universal wheel and Windows launchers without any user data."""

import sys
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parents[1]
version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
wheel = root / "dist" / f"agent_session_cleaner-{version}-py3-none-any.whl"
package = root / "dist" / f"AgentSessionCleaner-{version}-Windows.zip"
source = root / "src"
with ZipFile(wheel) as archive:
    for path in (source / "agent_session_cleaner").rglob("*"):
        if path.is_file() and (path.suffix == ".py" or path.parent.name == "web"):
            if archive.read(path.relative_to(source).as_posix()) != path.read_bytes():
                sys.exit(f"Rebuild the wheel first. Changed file: {path}")

requirements = (root / "requirements-windows.txt").read_text(encoding="utf-8").splitlines()
requirements[requirements.index(".")] = "./" + wheel.name
with ZipFile(package, "w", ZIP_DEFLATED) as archive:
    archive.write(wheel, wheel.name)
    archive.writestr("requirements-windows.txt", "\r\n".join(requirements) + "\r\n")
    for name in ("Start.cmd", "Build-EXE.cmd", "README-Windows.txt"):
        script = (root / "scripts/windows" / name).read_text(encoding="utf-8")
        script = script.replace("{{version}}", version)
        archive.writestr(name, script.replace("\n", "\r\n"))
    archive.write(root / "scripts/windows/ensure_install.py", "ensure_install.py")
    for name in ("scripts/launcher.py", "tests/frozen_cli.py", "README.md"):
        archive.write(root / name, Path(name).name)
print(package)
