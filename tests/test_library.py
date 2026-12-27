import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_session_cleaner.adapters.codex import CodexAdapter
from agent_session_cleaner.app import create_app
from agent_session_cleaner.db import Database
from agent_session_cleaner.library import Library


class LibraryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / ".codex"
        self.adapter = CodexAdapter(self.root)
        self.lib = Library([self.adapter], self.home)
        self.skill = self.home / ".agents/skills/report"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text(
            "---\nname: report\ndescription: >\n  Build a\n  report\nversion: 2.0\n---\n<script>text</script>"
        )
        (self.skill / "data.txt").write_text("extra")
        self.agent = self.root / "agents/helper.toml"
        self.agent.parent.mkdir(parents=True)
        self.agent.write_text('name="helper"\ndescription="Test"\ndeveloper_instructions="Do something"')
        (self.root / "config.toml").write_text('model="default-1"\nsecret="sensitive"')

    def detail(self, name):
        return self.lib.detail(next(i["id"] for i in self.lib.listing()["items"] if i["name"] == name))

    def test_edit_with_backup(self):
        for name, path in [("report", self.skill / "SKILL.md"), ("helper", self.agent)]:
            old = path.read_bytes()
            info = self.detail(name)
            edited = self.lib.edit(info["id"], info["revision"], 'New "text"\nLine 2')
            self.assertEqual(Path(edited["backup"]).read_bytes(), old)
            current = self.detail(name)
            self.assertEqual(current["text"], 'New "text"\nLine 2')
            self.assertEqual(current["description"], info["description"])
            with self.assertRaises(ValueError):
                self.lib.edit(info["id"], info["revision"], "stale")

    def test_metadata(self):
        item = self.detail("helper")
        self.assertEqual(item["model"], "default-1")
        self.assertTrue(item["inherited"])
        self.assertNotIn("sensitive", json.dumps(item))
        self.agent.write_text(self.agent.read_text() + '\nmodel="custom-v2"')
        item = self.detail("helper")
        self.assertEqual(item["model"], "custom-v2")
        self.assertFalse(item["inherited"])
        self.assertEqual(item["text"], "Do something")
        skill = self.detail("report")
        self.assertEqual(skill["description"], "Build a report")
        self.assertEqual(skill["text"], "<script>text</script>")
        self.assertEqual(skill["version"], "2.0")
        self.assertFalse(skill["model"])

    def test_disable_enable(self):
        for name, path in [("report", self.skill), ("helper", self.agent)]:
            active = self.detail(name)
            moved = self.lib.change(active["id"], "disable", active["revision"])
            self.assertFalse(path.exists())
            inactive = self.lib.detail(moved["id"])
            self.assertTrue(inactive["disabled"])
            self.lib.change(inactive["id"], "enable", inactive["revision"])
            self.assertTrue(path.exists())
            self.assertFalse(self.detail(name)["disabled"])
        self.assertEqual((self.skill / "data.txt").read_text(), "extra")

    def test_conflict_and_stale(self):
        item = self.detail("report")
        (self.skill / "data.txt").write_text("changed")
        with self.assertRaises(ValueError):
            self.lib.change(item["id"], "trash", item["revision"])
        item = self.detail("helper")
        self.lib.change(item["id"], "disable", item["revision"])
        item = self.detail("helper")
        self.agent.write_text("new")
        with self.assertRaises(ValueError):
            self.lib.change(item["id"], "enable", item["revision"])
        self.assertEqual(self.agent.read_text(), "new")
        self.assertTrue(Path(item["path"]).is_file())

    def test_protected(self):
        system = self.root / "skills/.system/tool"
        system.mkdir(parents=True)
        (system / "SKILL.md").write_text("system text")
        item = self.detail("tool")
        self.assertTrue(item["protected"])
        with self.assertRaises(ValueError):
            self.lib.change(item["id"], "trash", "0" * 64)
        with self.assertRaises(ValueError):
            self.lib.detail("../config.toml")

    def test_trash(self):
        item = self.detail("report")
        dest = self.home / "trash"
        with patch(
            "agent_session_cleaner.library.send2trash", side_effect=lambda raw: Path(raw).rename(dest)
        ):
            self.lib.change(item["id"], "trash", item["revision"])
        self.assertTrue((dest / "SKILL.md").exists())
        self.assertFalse(self.skill.exists())
        self.assertTrue(self.agent.exists())

    def test_api(self):
        try:
            from fastapi.testclient import TestClient
        except (RuntimeError, ImportError):
            self.skipTest("Install httpx")
        with patch.object(Path, "home", return_value=self.home):
            app = create_app(Database(self.home / "db"), [self.adapter], "token")
        with TestClient(app, base_url="http://127.0.0.1") as c:
            self.assertEqual(c.get("/api/library").status_code, 401)
            c.headers["x-cleaner-token"] = "token"
            listed = c.get("/api/library").json()["items"]
            self.assertEqual(len(listed), 2)
            url = "/api/library/" + listed[0]["id"]
            item = c.get(url).json()
            body = dict(action="disable", revision=item["revision"])
            self.assertEqual(c.post(url, json=body).status_code, 400)
            body["confirm"] = True
            self.assertEqual(c.post(url, json=body).status_code, 200)
            self.assertEqual(c.post(url, json=body).status_code, 409)
            self.assertEqual(c.get("/static/library.js").status_code, 200)
