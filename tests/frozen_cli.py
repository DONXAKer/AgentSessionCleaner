"""Smoke-test the installed onefile binary without touching a user store."""

import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

binary = str(Path(sys.argv[1]).resolve())
with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    args = [binary, "--db", str(root / "test.db"), "--json"]
    agents = json.loads(subprocess.check_output([*args, "agents"]))
    for agent in agents:
        args += ["--agent-root", f"{agent['agent']}={root / agent['agent']}"]
    sid = str(uuid.uuid4())
    log = root / "codex" / "sessions" / f"rollout-{sid}.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": work}}) + "\n")
    os.utime(log, (1, 1))
    subprocess.run([*args, "scan"], check=True)
    preview = json.loads(
        subprocess.check_output([*args, "delete", "codex:" + sid, "--trash", "--dry-run"])
    )
    assert len(preview["items"]) == 1 and not preview["items"][0]["blocked"], preview
    assert log.exists()
