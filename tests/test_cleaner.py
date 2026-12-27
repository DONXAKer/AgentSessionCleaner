import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from agent_session_cleaner.adapters.catalog import Catalog
from agent_session_cleaner.adapters.codex import CodexAdapter
from agent_session_cleaner.app import create_app
from agent_session_cleaner.cleanup import CleanupService
from agent_session_cleaner.cli import arguments, run
from agent_session_cleaner.db import Database
from agent_session_cleaner.evidence import _shell_segments, build_candidates
from agent_session_cleaner.models import Candidate, Session
from agent_session_cleaner.scanner import Scanner


class CliOutput(unittest.TestCase):
    def test_redirected_help_is_utf8(self):
        help_text = subprocess.check_output(
            [sys.executable, "-m", "agent_session_cleaner.cli", "--help"],
            env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        )
        self.assertIn("Локальная очистка", help_text.decode("utf-8"))


class Cleaner(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.db = Database(self.root / "test.db")
        self.adapter = CodexAdapter(self.root / "codex")
        self.service = CleanupService(self.db, [self.adapter])
        self.folder = self.root / "временная папка"
        self.folder.mkdir()
        self.file = self.adapter.root / "sessions/rollout-test.jsonl"
        self.file.parent.mkdir(parents=True)
        self.file.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "sid123", "cwd": str(self.root)}})
            + "\n{bad}\n"
        )
        os.utime(self.file, (1, 1))
        self.index = self.adapter.root / "session_index.jsonl"
        self.index.write_text('{"id":"sid123"}\n{"id":"other"}\n')
        self.process = self.enterContext(
            patch("agent_session_cleaner.cleanup.process_session_ids", return_value=set())
        )
        self.enterContext(patch("agent_session_cleaner.scanner.process_session_ids", return_value=set()))
        self.sid = self.db.create_scan()
        Scanner(self.db, [self.adapter]).run(self.sid)
        self.assertEqual(self.db.get_scan(self.sid)["status"], "completed")
        self.s = self.adapter.discover(set())[0]
        self.c = Candidate(self.s.uid, str(self.folder), "command", exists=True, is_dir=True)
        self.db.replace_scan_data(self.sid, [self.s], [self.c])

    def test_table_view_survives_port_change(self):
        try:
            from fastapi.testclient import TestClient
        except (RuntimeError, ImportError):
            self.skipTest("Install httpx for API tests")
        view = dict(
            order=[1, 3, 2, 4, 5, 6, 7], size="100", theme="dark", sort="title-asc", hidden={"3": True}
        )
        with TestClient(
            create_app(self.db, [self.adapter], "token"), base_url="http://127.0.0.1:8000"
        ) as client:
            self.assertEqual(client.put("/api/view", json=view).status_code, 401)
            client.headers["x-cleaner-token"] = "token"
            client.put("/api/view", json=view).raise_for_status()
            for bad in (dict(order=[1] * 7), dict(hidden={"1": True}), dict(widths={"3": -1})):
                self.assertEqual(client.put("/api/view", json={**view, **bad}).status_code, 400)
        with TestClient(
            create_app(self.db, [self.adapter], "other"), base_url="http://127.0.0.1:8001"
        ) as client:
            self.assertIn('"sort": "title-asc"', client.get("/").text)

    def test_dashboard_and_journal(self):
        try:
            from fastapi.testclient import TestClient
        except (RuntimeError, ImportError):
            self.skipTest("Install httpx for API tests")
        with self.file.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {"role": "user", "content": [{"text": "Read me"}]},
                    }
                )
                + "\n"
            )
        os.utime(self.file, (1, 1))
        self.s.cwd = str(self.root / "project")
        self.s.workspace_roots = []
        child = self.folder / "child"
        child.mkdir()
        self.c.size = 40
        inferred = Candidate(self.s.uid, str(child), "inferred", exists=True, is_dir=True, size=20)
        self.db.replace_scan_data(
            self.sid, [self.s, Session("codex", "other", "Test", "")], [self.c, inferred]
        )
        app = create_app(self.db, [self.adapter], "token")
        with (
            TestClient(app, base_url="http://127.0.0.1", headers={"X-Cleaner-Token": "token"}) as client,
            patch("agent_session_cleaner.cleanup.temp_roots", return_value={self.root}),
            patch("agent_session_cleaner.app.temp_roots", return_value={self.root}),
            patch("agent_session_cleaner.cleanup.system_path", return_value=False),
        ):
            rows = client.get("/api/sessions?kind=temporary&group=agent&limit=1").json()
            self.assertEqual(rows["inventory_count"], 2)
            self.assertEqual(rows["total"], 1)
            self.assertEqual(rows["sessions"][0]["group_label"], "codex")
            self.assertEqual(rows["selectable_ids"], [self.s.uid])
            url = "?scan_id=" + self.sid
            report = client.get("/api/recommendations" + url).json()
            self.assertEqual(report["temporary"], 40)
            self.assertEqual(report["available"], 0)
            self.assertFalse(any(i["auto"] for i in report["items"]))
            journal = client.get("/api/journal" + url + "&uid=" + self.s.uid).json()
            self.assertIn("Read me", journal["dialog"][0])
            self.assertTrue(journal["errors"])
            self.assertTrue(
                client.post("/api/export" + url, json=[self.s.uid]).content.startswith(b"PK")
            )
            self.assertIn("completed", client.get("/api/scans/" + self.sid + "/events").text)
            client.put("/api/settings", json={"keep_last": 1}).raise_for_status()
            self.assertNotIn(self.s.uid, client.get("/api/sessions").json()["selectable_ids"])
            self.assertTrue(self.service.policy(self.sid).inactive_reason(self.s.uid))

    def test_pause_resume_cancel(self):
        from threading import Event
        from time import monotonic, sleep

        started, release = Event(), Event()

        def discover(processes, on_found):
            started.set()
            release.wait(2)
            on_found(self.s)
            return [self.s]

        scanner = Scanner(self.db, [self.adapter])
        with patch.object(self.adapter, "discover", side_effect=discover), ThreadPoolExecutor(1) as pool:
            sid = scanner.start(pool)
            try:
                self.assertTrue(started.wait(2))
                self.assertTrue(scanner.control(sid, "pause"))
                release.set()
                until = monotonic() + 3
                while not self.db.get_scan(sid).get("progress", {}).get("paused"):
                    self.assertLess(monotonic(), until)
                    sleep(0.02)
                self.assertFalse(scanner.control("other", "resume"))
                self.assertTrue(scanner.control(sid, "resume"))
            except BaseException:
                scanner.control(sid, "cancel")
                raise
        self.assertEqual(self.db.get_scan(sid)["status"], "completed")
        started.clear()
        release.clear()
        with patch.object(self.adapter, "discover", side_effect=discover), ThreadPoolExecutor(1) as pool:
            sid = scanner.start(pool)
            self.assertTrue(started.wait(2))
            self.assertTrue(scanner.control(sid, "cancel"))
            release.set()
        self.assertEqual(self.db.get_scan(sid)["status"], "interrupted")

    def test_checkpoint_recovery(self):
        from agent_session_cleaner.scanner import ScanProgress

        live = self.db.create_scan()
        progress = ScanProgress(self.db, live, [self.adapter])
        progress.stage_row(self.s, {})
        progress.flush()
        scanner = Scanner(self.db, [self.adapter])
        scanner.recover()
        self.assertIn(self.s.uid, self.db.checkpoint())
        scanner.start()
        self.assertFalse(self.db.checkpoint())

    def preview(self):
        return self.service.preview(self.sid, [], [self.c.id], "permanent")

    def test_cleanup_options_and_external_confirmation(self):
        temp = self.root / "temp"
        external = self.root / "outside" / "data"
        project = self.folder / "cache"
        inferred = temp / "inferred"
        created = temp / "created"
        for path in (external, project, inferred, created):
            path.mkdir(parents=True)
        self.s.cwd = str(self.folder)
        self.s.workspace_roots = [str(self.folder)]
        items = [
            Candidate(self.s.uid, str(path), confidence, exists=True, is_dir=True, size=17)
            for path, confidence in (
                (external, "created"),
                (project, "command"),
                (inferred, "inferred"),
                (created, "command"),
            )
        ]
        self.db.replace_scan_data(self.sid, [self.s], items)
        with (
            patch("agent_session_cleaner.cleanup.temp_roots", return_value={temp}),
            patch("agent_session_cleaner.cleanup.system_path", return_value=False),
        ):
            choices = self.service.options(self.sid, [self.s.uid], [])["items"]
            self.assertEqual({i["id"] for i in choices if i["checked"]}, {items[3].id})
            self.assertEqual(
                {i["kind"] for i in choices}, {"project", "external", "temporary", "session"}
            )
            external_id = items[0].id
            _, preview = self.service.preview(self.sid, [], [external_id])
            self.assertTrue(preview["items"][0]["blocked"])
            token, preview = self.service.preview(
                self.sid, [], [external_id], confirmed_external_ids={external_id}
            )
            self.assertFalse(preview["items"][0]["blocked"])
            (external / "src").mkdir()
            self.assertEqual(self.service.execute(token)["items"][0]["status"], "blocked")
            self.assertTrue(external.exists())
            _, preview = self.service.preview(
                self.sid, [], [external_id], confirmed_external_ids={external_id}
            )
            self.assertTrue(preview["items"][0]["blocked"])

    def test_live_session_list_and_fallback(self):
        try:
            from fastapi.testclient import TestClient
        except (RuntimeError, ImportError):
            self.skipTest("Install httpx for API tests")
        from agent_session_cleaner.scanner import ScanProgress

        with TestClient(
            create_app(self.db, [self.adapter], "token"), base_url="http://127.0.0.1"
        ) as client:
            client.headers["x-cleaner-token"] = "token"
            live = self.db.create_scan()
            progress = ScanProgress(self.db, live, [self.adapter])
            progress.stage = "discovery"
            progress.publish()
            row = Session("codex", "new", "New", "", storage_paths=["test"])
            progress.stage_row(row)
            data = client.get("/api/sessions").json()
            self.assertEqual({r["analysis"] for r in data["sessions"]}, {"pending", "cached"})
            self.assertFalse(data["can_delete"])
            self.assertIn(row.uid, data["pending_ids"])
            payload = {"scan_id": live, "session_ids": [row.uid]}
            for operation in ("options", "preview"):
                self.assertEqual(
                    client.post("/api/deletions/" + operation, json=payload).status_code, 409
                )
            progress.stage = "analysis"
            progress.publish(force=True)
            progress.stage_row(row, {"temporary": {"count": 1, "bytes": 24}}, [{"path": "test"}])
            progress.flush()
            data = client.get("/api/sessions").json()
            self.assertEqual(data["total"], 1)
            self.assertEqual(data["sessions"][0]["analysis"], "ready")
            self.assertEqual(
                client.get("/api/sessions/codex:new").json()["candidates"][0]["path"], "test"
            )
            self.db.interrupt_scans()
            data = client.get("/api/sessions").json()
            self.assertFalse(data["can_delete"])
            self.assertEqual(data["fallback_scan_id"], self.sid)
            self.assertEqual(self.db.live_sessions(live), [])
            self.assertEqual(data["sessions"][0]["id"], self.s.uid)

    def test_priority_and_nested_folders(self):
        scanner = Scanner(self.db, [self.adapter])
        rows = [Session("codex", str(i), "", "", updated_at=i) for i in range(3)]
        pending = scanner.ordered(self.sid, rows)
        self.assertEqual(next(pending).id, "2")
        scanner.prioritize(self.sid, [rows[0].uid])
        self.assertEqual([r.id for r in pending], ["0", "1"])
        self.s.cwd = ""
        self.s.workspace_roots = []
        child = self.folder / "child"
        child.mkdir()
        inner = Candidate(self.s.uid, str(child), "inferred", exists=True, is_dir=True)
        self.db.replace_scan_data(self.sid, [self.s], [self.c, inner])
        choices = self.service.options(self.sid, [self.s.uid], [])["items"]
        self.assertFalse(any(i["checked"] for i in choices))
        self.assertEqual(next(i for i in choices if i["id"] == inner.id)["ancestors"], [self.c.id])

    def test_source_guard(self):
        nested = self.folder / "nested"
        nested.mkdir()
        for name in ("module.PY", "app.tsx", "Cargo.toml", ".git"):
            with self.subTest(name=name):
                source = nested / name
                source.write_text("test")
                for mode in ("permanent", "trash"):
                    _, data = self.service.preview(self.sid, [], [self.c.id], mode)
                    self.assertTrue(data["items"][0]["blocked"])
                source.unlink()
        token, data = self.preview()
        self.assertIsNone(data["items"][0]["blocked"])
        (nested / "main.rs").write_text("test")
        result = self.service.execute(token, "УДАЛИТЬ")
        self.assertEqual(result["items"][0]["status"], "blocked")
        self.assertTrue((nested / "main.rs").exists())

    def test_temp_only_across_pages(self):
        try:
            from fastapi.testclient import TestClient
        except (RuntimeError, ImportError):
            self.skipTest("Install httpx for API tests")
        self.s.cwd = str(self.folder)
        self.s.workspace_roots = [str(self.folder)]
        paths = [self.root / f"cache-{i:02}" for i in range(53)]
        paths.extend([self.folder / "project-data", self.root / "with-source"])
        for path in paths:
            path.mkdir()
        (paths[-1] / "app.js").write_text("test")
        items = [Candidate(self.s.uid, str(p), "created", exists=True, is_dir=True) for p in paths]
        self.db.replace_scan_data(self.sid, [self.s], items)
        expected = {c.id for c in items[:53]}
        with TestClient(
            create_app(self.db, [self.adapter], "token"), base_url="http://127.0.0.1"
        ) as client:
            client.headers["x-cleaner-token"] = "token"
            url = f"/api/folders?scan_id={self.sid}&temporary=true"
            data = client.get(url + "&offset=50").json()
            self.assertEqual(len(data["folders"]), 3)
            self.assertEqual(set(data["selectable_ids"]), expected)
            self.assertEqual(client.get(url + "&q=cache-52").json()["selectable_ids"], [items[52].id])
            body = {"scan_id": self.sid, "candidate_ids": [c.id for c in items], "temporary_only": True}
            preview = client.post("/api/deletions/preview", json=body).json()
            self.assertEqual({i["id"] for i in preview["items"] if not i["blocked"]}, expected)
            body["session_ids"] = [self.s.uid]
            self.assertEqual(client.post("/api/deletions/preview", json=body).status_code, 400)
        rows = run(arguments(["folders", "--temporary"]), self.db, [self.adapter])
        self.assertEqual({r["id"] for r in rows}, expected)

    def test_permanent(self):
        token, data = self.preview()
        self.assertIsNone(data["items"][0]["blocked"])
        with self.assertRaises(ValueError):
            self.service.execute(token)
        self.assertTrue(self.folder.exists())
        self.service.execute(token, "УДАЛИТЬ")
        self.assertFalse(self.folder.exists())
        with self.assertRaises(ValueError):
            self.service.execute(token, "УДАЛИТЬ")

    def test_trash_error_never_unlinks(self):
        token, _ = self.service.preview(self.sid, [self.s.uid], [])
        with patch("agent_session_cleaner.cleanup.send2trash", side_effect=OSError("locked")) as trash:
            result = self.service.execute(token)
        trash.assert_called_once()
        self.assertEqual(result["status"], "partial")
        self.assertTrue(self.file.exists())
        self.assertIn("sid123", self.index.read_text())

    def test_partial_index(self):
        attachment = self.adapter.root / "attachments/sid123"
        attachment.mkdir(parents=True)
        self.s.storage_paths.append(str(attachment))
        self.db.replace_scan_data(self.sid, [self.s], [])
        token, _ = self.service.preview(self.sid, [self.s.uid], [])
        with patch("agent_session_cleaner.cleanup.send2trash", side_effect=[None, OSError("locked")]):
            self.service.execute(token)
        self.assertIn("sid123", self.index.read_text())

    def test_index_backup(self):
        token, _ = self.service.preview(self.sid, [self.s.uid], [], "permanent")
        result = self.service.execute(token, "УДАЛИТЬ")
        self.assertEqual(result["status"], "completed")
        self.assertNotIn("sid123", self.index.read_text())
        self.assertIn("sid123", Path(result["items"][0]["backup_path"]).read_text())

    def test_changed_child(self):
        child = self.folder / "child"
        child.write_text("before")
        token, _ = self.preview()
        child.write_text("after")
        self.assertEqual(self.service.execute(token, "УДАЛИТЬ")["items"][0]["status"], "blocked")
        self.assertTrue(child.exists())

    def test_shared(self):
        second = Session("codex", "other", "title", "", None, None, active=True)
        self.db.replace_scan_data(
            self.sid, [self.s, second], [self.c, Candidate(second.uid, str(self.folder), "command")]
        )
        self.assertTrue(self.preview()[1]["items"][0]["blocked"])

    def test_new_process(self):
        token, _ = self.preview()
        self.process.return_value = {"codex resume sid123"}
        self.assertEqual(self.service.execute(token, "УДАЛИТЬ")["items"][0]["status"], "blocked")

    def test_exclude(self):
        token, _ = self.preview()
        self.db.configure({"excluded": [self.s.uid]})
        self.assertEqual(self.service.execute(token, "УДАЛИТЬ")["items"][0]["status"], "blocked")

    def test_protected(self):
        for target in (self.root, self.adapter.root, Path.home(), Path.cwd()):
            self.c.path = str(target)
            self.db.replace_scan_data(self.sid, [self.s], [self.c])
            self.assertTrue(self.preview()[1]["items"][0]["blocked"])

    def test_link(self):
        try:
            (self.folder / "link").symlink_to(self.file)
        except OSError:
            self.skipTest("Symlink creation unavailable")
        self.assertTrue(self.preview()[1]["items"][0]["blocked"])

    def test_expired(self):
        _, data = self.preview()
        with self.assertRaises(ValueError):
            self.service.execute(self.db.create_preview(data, -1), "УДАЛИТЬ")

    def test_claim(self):
        token, _ = self.preview()

        def claim(_):
            try:
                self.db.claim(token)
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(claim, range(2))), 1)

    def test_retention(self):
        self.preview()
        for i in range(7):
            self.db.finish_scan(self.db.create_scan(), "completed", {})
        self.db.maintain()
        self.assertTrue(self.db.get_scan(self.sid))
        with self.db._connect() as con:
            self.assertEqual(con.execute("select count(*) from scans").fetchone()[0], 6)

    def test_windows(self):
        self.assertEqual(_shell_segments(r'md "C:\New Folder"')[0][1], r"C:\New Folder")
        events = [
            dict(
                kind="tool",
                source="x",
                line=1,
                tool="powershell",
                args={"command": 'New-Item -ItemType Directory -Path "new dir"; md abc'},
            )
        ]
        self.assertEqual(
            {Path(c.path).name for c in build_candidates(self.s, events)}, {"abc", "new dir"}
        )

    def test_cli(self):
        def invoke(*args):
            return run(arguments(args), self.db, [self.adapter])

        self.assertEqual(invoke("list", "--sort", "size", "--json")[0]["id"], self.s.uid)
        self.assertEqual(invoke("folders", "--existing")[0]["id"], self.c.id)
        self.assertEqual(invoke("clean", "--inactive")["mode"], "trash")
        self.assertTrue(self.file.exists())
        self.assertIn("Ошибка", invoke("show", self.s.uid)["session"]["error"])
        out = self.root / "backup.zip"
        invoke("export", self.s.uid, "--output", str(out))
        with ZipFile(out) as archive:
            self.assertEqual(len(archive.namelist()), 1)
        self.assertEqual(invoke("cache", "clear")["files"], 0)

    def test_catalog(self):
        with closing(sqlite3.connect(self.root / "opencode.db")) as con, con:
            con.execute("create table session(id text, directory text, title text)")
            con.execute("insert into session values ('s1','dir','title')")
        a = Catalog("opencode", self.root)
        self.assertTrue(a.read_only)
        self.assertEqual(a.discover(set())[0].id, "s1")

    def test_api(self):
        try:
            from fastapi.testclient import TestClient
        except (RuntimeError, ImportError):
            self.skipTest("Install httpx for API tests")
        with TestClient(
            create_app(self.db, [self.adapter], "token"), base_url="http://127.0.0.1"
        ) as client:
            from agent_session_cleaner import __version__
            import tomllib

            metadata = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text("utf-8"))
            self.assertEqual(metadata["project"]["version"], __version__)
            page = client.get("/")
            self.assertIn(f"локальные данные · {__version__}", page.text)
            self.assertIn(f"/static/app.js?v={__version__}", page.text)
            self.assertIn("no-store", page.headers["cache-control"])
            self.assertEqual(client.get("/api/settings").status_code, 401)
            client.headers["x-cleaner-token"] = "token"
            for url in (
                "sessions?limit=1",
                "folders?scan_id=" + self.sid,
                "sessions/" + self.s.uid,
                "history",
                "settings",
            ):
                self.assertEqual(client.get("/api/" + url).status_code, 200)
            result = client.post(
                "/api/deletions/preview",
                json={"scan_id": self.sid, "mode": "permanent", "candidate_ids": [self.c.id]},
            )
            payload = {"token": result.json()["token"]}
            self.assertEqual(client.post("/api/deletions", json=payload).status_code, 409)
            payload["confirmation"] = "УДАЛИТЬ"
            self.assertEqual(client.post("/api/deletions", json=payload).json()["status"], "completed")

    def test_nested_and_fallback(self):
        child = self.folder / "nested"
        child.mkdir()
        inner = Candidate(self.s.uid, str(child), "command")
        self.db.replace_scan_data(self.sid, [self.s], [self.c, inner])
        _, data = self.service.preview(self.sid, [], [self.c.id, inner.id])
        self.assertEqual(len(data["duplicates"]), 1)
        self.assertEqual(len(data["items"]), 1)
        self.process.side_effect = RuntimeError("no processes")
        self.assertEqual(self.preview()[1]["items"][0]["blocked"], "no processes")

    def test_large_inode(self):
        self.db.save_file_events("test", 2**100, 4, 1, 4, 1, [])
        self.assertEqual(self.db.get_file_events("test")["inode"], 2**100)

    def test_cache_disabled(self):
        self.db.cache("clear")
        self.db.configure({"cache_enabled": False})
        Scanner(self.db, [self.adapter]).run(self.db.create_scan())
        self.assertEqual(self.db.cache()["files"], 0)

    def test_archive_and_read_only(self):
        archive = self.adapter.root / "archived_sessions"
        archive.mkdir()
        self.file.rename(archive / self.file.name)
        self.assertTrue(self.adapter.discover(set())[0].archived)
        qwen = Catalog("qwen", self.root)
        log = self.root / "projects/p/chats/session.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text('{"cwd": "test"}\n')
        rows = qwen.discover(set())
        self.db.replace_scan_data(self.sid, rows, [])
        _, data = CleanupService(self.db, [qwen]).preview(self.sid, [rows[0].uid], [])
        self.assertTrue(data["items"][0]["blocked"])

    def test_temp_outside_project(self):
        self.s.workspace_roots = [str(self.root / "another")]
        self.db.replace_scan_data(self.sid, [self.s], [self.c])
        self.assertIsNone(self.preview()[1]["items"][0]["blocked"])

    def test_cache_and_history(self):
        self.assertEqual(self.db.cache("compact")["files"], 1)
        token, _ = self.preview()
        self.service.execute(token, "УДАЛИТЬ")
        self.assertEqual(self.db.history()[0]["mode"], "permanent")

    def test_reject_automated_permanent(self):
        a = arguments(["delete", self.s.uid, "--permanent", "--yes"])
        with self.assertRaises(ValueError):
            run(a, self.db, [self.adapter])
        self.assertTrue(self.file.exists())

    def test_command_is_not_proof(self):
        from agent_session_cleaner.evidence import extract_calls

        events = extract_calls(dict(name="mkdir", args={"path": "abc"}), "log", 1)
        self.assertEqual(build_candidates(self.s, events)[0].confidence, "command")
        events = extract_calls(
            dict(name="mkdir", args={"path": "abc"}, result={"created": True}), "log", 2
        )
        self.assertEqual(build_candidates(self.s, events)[0].confidence, "created")

    def test_batch_index_once(self):
        second = self.file.with_name("rollout-2.jsonl")
        second.write_text('{"type":"session_meta","payload":{"id":"other"}}\n')
        os.utime(second, (1, 1))
        sessions = self.adapter.discover(set())
        self.db.replace_scan_data(self.sid, sessions, [])
        token, _ = self.service.preview(self.sid, [s.uid for s in sessions], [], "permanent")
        result = self.service.execute(token, "УДАЛИТЬ")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.index.read_text(), "")
        self.assertEqual(len({r["backup_path"] for r in result["items"]}), 1)

    def test_real_cli_confirmation(self):
        from contextlib import redirect_stderr
        from io import StringIO

        a = arguments(["delete", self.s.uid, "--permanent"])
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="УДАЛИТЬ"),
            redirect_stderr(StringIO()),
        ):
            result = run(a, self.db, [self.adapter])
        self.assertEqual(result["status"], "completed")
        self.assertFalse(self.file.exists())
        self.assertEqual(self.db.list_sessions(result["scan"]["id"]), [])

    def test_repeat_flags(self):
        opts = arguments(
            [
                "--agent-root",
                "codex=foo",
                "--disable",
                "qwen",
                "scan",
                "--agent-root",
                "kimi=bar",
                "--disable",
                "gemini",
            ]
        )
        self.assertEqual(opts.disable, ["qwen", "gemini"])
        self.assertEqual(
            dict(opts.agent_root), {"codex": Path("foo").absolute(), "kimi": Path("bar").absolute()}
        )

    def test_incremental_rewrite(self):
        from agent_session_cleaner.evidence import EventExtractor

        extractor = EventExtractor(self.db)

        def record(name):
            return json.dumps({"name": "mkdir", "args": {"path": name}}) + "\n"

        self.file.write_text(record("first"))
        extractor.extract(str(self.file))
        self.file.write_text(record("second") + record("third"))
        events = extractor.extract(str(self.file))
        self.assertEqual([x["args"]["path"] for x in events], ["second", "third"])
        with self.file.open("a") as out:
            out.write(record("fourth"))
        self.assertEqual([x["line"] for x in extractor.extract(str(self.file))], [1, 2, 3])

    def test_invalid_patch_event(self):
        with self.file.open("a") as out:
            out.write('{"name":"apply_patch","args":[]}\n{"name":"mkdir","args":{"path":"valid"}}\n')
        sid = Scanner(self.db, [self.adapter]).start()
        self.assertEqual(self.db.get_scan(sid)["status"], "completed")
        self.assertIn("apply_patch", self.db.get_session(sid, self.s.uid)["error"])
        self.assertEqual(len(self.db.list_candidates(sid)), 1)

    def test_shell_operands(self):
        def paths(tool, cmd):
            events = [dict(kind="tool", source="x", line=1, tool=tool, args={"command": cmd})]
            return {
                Path(c.path).relative_to(self.root).as_posix() for c in build_candidates(self.s, events)
            }

        self.assertEqual(
            paths("powershell", "New-Item -ItemType Directory -Path foo -ErrorAction Stop"), {"foo"}
        )
        self.assertEqual(paths("bash", "mkdir foo > out.txt"), {"foo"})
        self.assertEqual(paths("powershell", 'Set-Location -Path "new dir"; md foo'), {"new dir/foo"})
        self.assertEqual(paths("cmd", 'cd /d "other" & md target'), {"other/target"})
        self.assertEqual(
            paths("powershell", "New-Item -ItemType Directory -Unknown value -Path foo"), set()
        )
        self.assertEqual(paths("bash", "mkdir a\nmkdir b"), {"a", "b"})

    def test_process_refresh_between_items(self):
        other = self.file.with_name("rollout-2.jsonl")
        other.write_text('{"type":"session_meta","payload":{"id":"other"}}\n')
        os.utime(other, (1, 1))
        sessions = self.adapter.discover(set())
        self.db.replace_scan_data(self.sid, sessions, [])
        token, preview = self.service.preview(self.sid, [s.uid for s in sessions], [], "permanent")
        self.process.side_effect = lambda: (
            set()
            if all(Path(i["path"]).exists() for i in preview["items"])
            else {"codex resume sid123 other"}
        )
        results = self.service.execute(token, "УДАЛИТЬ")["items"]
        self.assertEqual(sorted(r["status"] for r in results), ["blocked", "success"])
        self.assertEqual(sum(f.exists() for f in (other, self.file)), 1)

    def test_frozen_parent_and_inaccessible_agent(self):
        import sys

        from agent_session_cleaner.system import _process_lines

        with patch.object(sys, "frozen", True, create=True):
            rows = [(os.getppid(), "asc.exe", sys.executable, "asc.exe delete codex:sid123")]
            self.assertEqual(_process_lines(rows, True), set())
            rows.append((-1, "codex.exe", None, None))
            with self.assertRaises(RuntimeError):
                _process_lines(rows, True)
            self.assertEqual(_process_lines([(-1, "System", None, None)], True), set())

    def test_parallel_index(self):
        def task(sid):
            return self.adapter.update_index({"session_id": sid}, self.root / "backup" / sid)

        with ThreadPoolExecutor(max_workers=2) as pool:
            backups = list(pool.map(task, ["sid123", "other"]))
        self.assertEqual(self.index.read_text(), "")
        self.assertTrue(all(Path(p).exists() for p in backups))

    def test_external_index_replacement(self):
        original_link = os.link

        def competing_link(source, target, **kwargs):
            if Path(target) == self.index and Path(source).name == "updated":
                self.index.write_text('{"id":"concurrent"}\n')
            return original_link(source, target, **kwargs)

        with patch("os.link", side_effect=competing_link), self.assertRaises(ValueError):
            self.adapter.update_index(self.s.as_dict(), self.root / "backup")
        self.assertIn("concurrent", self.index.read_text())
        self.assertIn("sid123", (self.root / "backup/session_index.jsonl").read_text())

    def test_failed_attachment_keeps_log(self):
        folder = self.adapter.root / "attachments/sid123"
        folder.mkdir(parents=True)
        self.db.replace_scan_data(self.sid, self.adapter.discover(set()), [])
        token, _ = self.service.preview(self.sid, [self.s.uid], [])
        with patch("agent_session_cleaner.cleanup.send2trash", side_effect=OSError("locked")) as trash:
            result = self.service.execute(token)
        self.assertEqual(trash.call_count, 1)
        self.assertTrue(self.file.exists() and folder.exists())
        self.assertEqual({r["status"] for r in result["items"]}, {"error", "blocked"})

    def test_recover_old_partial(self):
        folder = self.adapter.root / "attachments/sid123"
        folder.mkdir(parents=True)
        self.db.replace_scan_data(self.sid, self.adapter.discover(set()), [])
        token, preview = self.service.preview(self.sid, [self.s.uid], [])
        for i in preview["items"]:
            self.db.save_deletion_result(token, i, "success" if i["path"] == str(self.file) else "error")
        self.db.set_batch_status(token, "partial")
        self.file.unlink()
        sid = Scanner(self.db, [self.adapter]).start()
        self.assertEqual(self.db.get_session(sid, self.s.uid)["storage_paths"], [str(folder)])

    def test_live_progress_by_provider(self):
        second = Catalog("qwen", self.root / "qwen")
        scan_id = self.db.create_scan()
        snapshots = []
        write = self.db.update_progress

        def capture(key, progress):
            write(key, progress)
            snapshots.append(self.db.get_scan(key)["progress"])

        with (
            patch.object(self.db, "update_progress", side_effect=capture),
            patch("agent_session_cleaner.scanner.monotonic", side_effect=range(100)),
            patch.object(second, "discover", return_value=[Session("qwen", "s", "", "")]),
        ):
            Scanner(self.db, [self.adapter, second]).run(scan_id)
        discovery = [p for p in snapshots if p["stage"] == "discovery" and p["current"] == "codex"]
        self.assertEqual(discovery[-1]["agents"]["codex"]["found"], 1)
        analysis = [p for p in snapshots if p["stage"] == "analysis"]
        self.assertEqual([p["current"] for p in analysis], ["codex", "codex", "qwen", "qwen"])
        self.assertEqual(analysis[2]["agents"]["codex"]["processed"], 1)
        self.assertEqual(analysis[2]["agents"]["qwen"]["processed"], 0)
        self.assertEqual(snapshots[-1]["stage"], "saving")
        self.assertEqual(snapshots[-1]["agents"]["qwen"]["processed"], 1)
        self.assertNotIn("progress", self.db.get_scan(scan_id))
        self.assertEqual(self.db.get_scan(scan_id)["status"], "completed")

    def test_scan_recovery_and_exclusion(self):
        from agent_session_cleaner.locks import Busy

        orphan = self.db.create_scan()
        self.db.update_progress(orphan, {"stage": "analysis"})
        create_app(self.db, [self.adapter], "test")
        self.assertEqual(self.db.get_scan(orphan)["status"], "interrupted")
        self.assertNotIn("progress", self.db.get_scan(orphan))
        scanner = Scanner(self.db, [self.adapter])
        with scanner._lock():
            live = self.db.create_scan()
            create_app(self.db, [self.adapter], "test")
            self.assertEqual(self.db.get_scan(live)["status"], "running")
            with self.assertRaises(Busy):
                Scanner(self.db, [self.adapter]).start()
        self.assertEqual(self.db.get_scan(scanner.start())["status"], "completed")

    @unittest.skipIf(os.name == "nt", "Windows prevents renaming open parent handles")
    def test_parent_swap_does_not_redirect(self):
        parent = self.root / "parent"
        parent.mkdir()
        target = parent / "selected"
        target.mkdir()
        outside = self.root / "outside"
        other = outside / "selected"
        other.mkdir(parents=True)
        (other / "untouched").write_text("outside")
        self.c.path = str(target)
        self.db.replace_scan_data(self.sid, [self.s], [self.c])
        token, _ = self.preview()
        rename = os.rename

        def swap(src, dst, **kw):
            if src == "selected" and parent.is_dir() and not parent.is_symlink():
                rename(parent, self.root / "old-parent")
                parent.symlink_to(outside, target_is_directory=True)
            return rename(src, dst, **kw)

        with patch("os.rename", side_effect=swap):
            self.service.execute(token, "УДАЛИТЬ")
        self.assertTrue(parent.is_symlink())
        self.assertEqual((other / "untouched").read_text(), "outside")

    def test_legacy_snapshot_sort(self):
        second = Session("kimi", "legacy", "legacy", "", None, None)
        self.db.replace_scan_data(self.sid, [self.s, second], [])
        with self.db._connect() as con:
            con.execute("UPDATE sessions SET updated_at='2026-07-16T16:50:05.745Z' WHERE agent='kimi'")
        rows = run(arguments(["list"]), self.db, [self.adapter])
        self.assertEqual(rows[0]["id"], second.uid)
        self.assertIsInstance(rows[0]["updated"], int)

    def test_external_append_before_publish(self):
        rename = os.rename

        def append_on_rename(source, target, **kwargs):
            if Path(source) == self.index:
                with self.index.open("a") as out:
                    out.write('{"id":"concurrent"}\n')
            return rename(source, target, **kwargs)

        with patch("os.rename", side_effect=append_on_rename), self.assertRaises(ValueError):
            self.adapter.update_index(self.s.as_dict(), self.root / "backup")
        self.assertIn("concurrent", self.index.read_text())
        self.assertIn("sid123", self.index.read_text())

    def test_no_hardlinks_keeps_index(self):
        original = self.index.read_bytes()
        with patch("os.link", side_effect=OSError("unsupported")), self.assertRaises(OSError):
            self.adapter.update_index(self.s.as_dict(), self.root / "backup")
        self.assertEqual(self.index.read_bytes(), original)

    def test_sort_columns_and_changed_scan(self):
        try:
            from fastapi.testclient import TestClient
        except (RuntimeError, ImportError):
            self.skipTest("Install httpx for API tests")
        rows = [
            Session("codex", str(i), f"Item {i:03}", "", updated_at=i, storage_size=i) for i in range(60)
        ]
        rows[1].agent = "qwen"
        folders = [
            Candidate(
                rows[i].uid, str(self.root / f"{i}-{n}"), "created", exists=True, is_dir=True, size=size
            )
            for i, n, size in [(0, 0, 100), (1, 0, 5), (1, 1, 3)]
        ]
        self.db.replace_scan_data(self.sid, rows, folders)
        with TestClient(
            create_app(self.db, [self.adapter], "token"), base_url="http://127.0.0.1"
        ) as client:
            client.headers["x-cleaner-token"] = "token"
            for sort, desc, expected in (
                ("title", False, 0),
                ("agent", True, 1),
                ("size", True, 59),
                ("temporary_count", True, 1),
                ("temporary_bytes", True, 0),
                ("updated", False, 0),
            ):
                page = client.get("/api/sessions", params=dict(sort=sort, desc=desc, limit=1)).json()
                self.assertEqual(page["sessions"][0]["id"], rows[expected].uid, sort)
                self.assertEqual(page["total"], 60)
            latest = self.db.create_scan()
            self.db.finish_scan(latest, "completed", {})
            for operation in ("options", "preview"):
                response = client.post(
                    "/api/deletions/" + operation,
                    json={"scan_id": self.sid, "session_ids": [rows[0].uid]},
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()["detail"]["code"], "scan_changed")
                self.assertIn("Список обновился", response.json()["detail"]["message"])

    def test_selectable_sessions_across_pages(self):
        try:
            from fastapi.testclient import TestClient
        except (RuntimeError, ImportError):
            self.skipTest("Install httpx for API tests")
        rows = [Session("codex", str(i), "matching", "project", updated_at=100 + i) for i in range(1050)]
        rows[0].active = True
        self.db.configure({"excluded": [rows[1].uid]})
        rows.extend(
            [
                Session("qwen", "ro", "matching", "project"),
                Session("codex", "other", "other", "project"),
                Session("codex", "outside", "matching", "different"),
            ]
        )
        self.db.replace_scan_data(self.sid, rows, [])
        with TestClient(
            create_app(self.db, [self.adapter], "token"), base_url="http://127.0.0.1"
        ) as client:
            client.headers["x-cleaner-token"] = "token"
            url = "/api/sessions?limit=50&q=matching&project=project"
            first = client.get(url).json()
            last = client.get(url + "&offset=1050").json()
            self.assertEqual(len(first["sessions"]), 50)
            self.assertEqual(len(last["sessions"]), 1)
            self.assertEqual(first["total"], 1051)
            self.assertEqual(first["selectable_ids"], last["selectable_ids"])
            ids = first["selectable_ids"]
            self.assertEqual(set(ids), {row.uid for row in rows[2:1050]})
            self.assertEqual(len(self.db.get_sessions(self.sid, ids)), 1048)
            self.assertEqual(client.get(url + "&status=active").json()["selectable_ids"], [])
            running = self.db.create_scan()
            self.assertEqual(client.get(url + "&scan_id=" + running).json()["selectable_ids"], [])
