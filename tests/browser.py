"""Run directly with Playwright and httpx. All requests stay in TestClient."""

import os
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from agent_session_cleaner.adapters.codex import CodexAdapter
from agent_session_cleaner.app import create_app
from agent_session_cleaner.db import Database
from agent_session_cleaner.models import Candidate, Session
from agent_session_cleaner.scanner import Scanner

with tempfile.TemporaryDirectory() as temp, sync_playwright() as pw:
    root = Path(temp).resolve()
    adapter = CodexAdapter(root / "codex")
    log = adapter.root / "sessions/rollout-browser.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text('{"type":"session_meta","payload":{"id":"fixture-4538-1894"}}\n')
    os.utime(log, (1, 1))
    agent = adapter.root / "agents/browser-test.toml"
    agent.parent.mkdir()
    agent.write_text(
        'name="browser-test"\nmodel="model-fixture-1"\ndeveloper_instructions="<b>plain text</b>"'
    )
    db = Database(root / "db")
    Scanner(db, [adapter]).run(db.create_scan())
    initial = db.latest_scan()["id"]
    session = adapter.discover(set())[0]
    candidates = []
    for i in range(54):
        folder = root / f"cache-{i:02}"
        folder.mkdir()
        candidates.append(Candidate(session.uid, str(folder), "created", exists=True, is_dir=True))
    (folder / "main.py").write_text("print(1)")
    db.replace_scan_data(
        initial,
        [session, *[Session("codex", str(i), "bulk", "test", active=i == 0) for i in range(53)]],
        candidates,
    )
    browser = pw.chromium.launch()
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    with TestClient(create_app(db, [adapter], "local"), base_url="http://127.0.0.1") as client:

        def route(r):
            req = r.request
            # TestClient buffers streaming responses. Exercise the polling fallback here.
            if req.url.endswith("/events"):
                r.fulfill(status=503, body="")
                return
            response = client.request(
                req.method, req.url, headers=req.headers, content=req.post_data_buffer
            )
            r.fulfill(status=response.status_code, body=response.content, headers=dict(response.headers))

        page.route("**/*", route)
        page.goto("http://127.0.0.1/?token=local")
        with page.expect_response("**/api/view") as response:
            page.locator("#pagesize").select_option("25")
        assert response.value.ok
        page.reload()
        expect(page.locator("#pagesize")).to_have_value("25")
        expect(page.locator("#sessions-body .session-check")).to_have_count(25)
        page.locator("#group").select_option("agent")
        expect(page.locator(".group-row")).to_have_text("codex")
        page.locator("#path-filter").select_option("temporary")
        expect(page.locator("#sessions-body .session-check")).to_have_count(1)
        page.locator("#path-filter").select_option("")
        page.locator("#group").select_option("")
        page.locator("#pagesize").select_option("50")
        expect(page.locator("#sessions-body .session-check")).to_have_count(50)
        page.locator("#open-temp").click()
        expect(page.locator("#select-temp")).to_contain_text("(53)")
        page.locator("#select-temp").click()
        expect(page.locator("#selection-breakdown")).to_have_text("0 сессий · 53 папок")
        page.locator("#next").click()
        expect(page.locator("#extra .candidate-check:checked")).to_have_count(3)
        page.locator("#preview-button").click()
        page.locator("#review-options").click()
        expect(page.locator(".preview-item")).to_have_count(53)
        page.locator("#close-preview").click()
        page.locator("#temp").uncheck()
        expect(page.locator("#selection-bar")).to_be_hidden()
        page.locator('[data-tab="sessions"]').click()
        page.locator("#search").fill("bulk")
        expect(page.locator("#select-filtered")).to_contain_text("(52)")
        page.locator("#select-filtered").click()
        expect(page.locator("#selection-count")).to_contain_text("52")
        page.locator("#next").click()
        expect(page.locator("#page")).to_have_text("2 / 2")
        expect(page.locator(".session-check:enabled:not(:checked)")).to_have_count(0)
        page.locator(".session-check:enabled").first.uncheck()
        expect(page.locator("#selection-count")).to_contain_text("51")
        page.locator("#select-filtered").click()
        expect(page.locator("#selection-count")).to_contain_text("52")
        page.locator("#select-filtered").click()
        expect(page.locator("#selection-bar")).to_be_hidden()
        page.locator("#search").fill("no matches")
        expect(page.locator("#empty-state")).to_be_visible()
        page.locator("#scan-button").click()
        expect(page.locator("#table-message")).to_contain_text("Обновляем")
        expect(page.locator("#empty-state")).to_be_hidden()
        expect(page.locator("#scan-button")).to_be_enabled()
        page.locator("#search").fill("")
        page.locator(".session-check").check()
        page.locator("#preview-button").click()
        expect(page.locator("#review-options")).to_be_disabled()
        page.locator('[data-group="session"]').check()
        page.locator("#review-options").click()
        expect(page.locator("#trash-label")).to_be_visible()
        page.locator("#close-preview").click()
        page.locator("#permanent").click()
        page.locator('[data-group="session"]').check()
        page.locator("#review-options").click()
        expect(page.locator("#execute-button")).to_be_disabled()
        page.locator("#word").fill("УДАЛИТЬ")
        expect(page.locator("#execute-button")).to_be_enabled()
        page.locator("#execute-button").click()
        expect(page.locator(".result-success")).to_be_visible()
        assert not log.exists()
        page.locator("#close-preview").click()
        for tab, selector in (
            ("overview", "h2"),
            ("history", "[data-batch]"),
            ("folders", "#temp"),
            ("settings", "#retain"),
        ):
            page.locator(f'[data-tab="{tab}"]').click()
            expect(page.locator("#extra " + selector)).to_be_visible()
        page.locator('[data-tab="library"]').click()
        page.get_by_label("Поиск по библиотеке").fill("model-fixture-1")
        page.locator(".definition").click()
        expect(page.locator("#library-dialog pre")).to_have_text("<b>plain text</b>")
        expect(page.locator("#library-dialog pre b")).to_have_count(0)
        page.on("dialog", lambda dialog: dialog.accept())
        page.locator('[data-action="disable"]').click()
        expect(page.locator(".definition-state")).to_have_text("Отключён")
        assert not agent.exists()
        page.locator(".definition").click()
        page.locator('[data-action="enable"]').click()
        expect(page.locator(".definition-state")).to_have_text("Установлен")
        assert agent.exists()
        live = db.create_scan()
        pending = Session("codex", "live", "Загружаемая сессия", "/test")
        db.publish_sessions(live, [(dict(pending.as_dict(), analysis="pending"), [])])
        agents = {"codex": {"found": 12, "processed": 0}, "qwen": {"found": 3, "processed": 0}}
        db.update_progress(live, {"stage": "discovery", "current": "qwen", "agents": agents})
        page.reload()
        expect(page.locator("#scan-progress")).to_contain_text("провайдер 2 из 2")
        expect(page.locator("#scan-progress progress")).to_have_count(0)
        expect(page.locator("#scan-spinner")).to_be_visible()
        expect(page.locator("#scan-progress")).to_have_css("position", "sticky")
        held = []
        page.route("**/api/sessions/codex*live?*", lambda r: held.append(r))
        live_row = page.locator('tr[data-session="codex:live"]')
        live_row.locator(".pending-cell").first.click()
        expect(page.locator("#drawer-title")).to_have_text(pending.title)
        expect(page.locator("#drawer-content")).to_contain_text("Проверяем папки")
        agents["codex"]["processed"] = 7
        db.update_progress(live, {"stage": "analysis", "current": "codex", "agents": agents})
        expect(page.locator("#scan-progress")).to_contain_text("7 из 15")
        expect(page.locator(".scan-agents .current")).to_contain_text("7 из 12")
        expect(page.locator("#scan-progress progress")).to_have_attribute("value", "7")
        assert len(held) == 1
        ready = dict(pending.as_dict(), analysis="ready", title="Сессия обработана")
        db.publish_sessions(live, [(ready, [])])
        held.pop().fulfill(json={"session": ready, "candidates": []})
        page.unroute("**/api/sessions/codex*live?*")
        expect(page.locator("#drawer-title")).to_have_text(ready["title"])
        page.locator("#close-drawer").click()
        live_row.locator(".session-check").check()
        expect(page.locator("#details-drawer")).to_be_hidden()
        expect(page.locator("#preview-button")).to_be_disabled()
        db.finish_scan(live, "failed", {})
        expect(page.locator("#scan-progress")).to_contain_text("Ошибка сканирования")
        for status, message in (
            ("failed", "Ошибка сканирования"),
            ("interrupted", "Сканирование прервано"),
        ):
            db.finish_scan(db.create_scan(), status, {})
            page.reload()
            expect(page.locator("#scan-progress")).to_contain_text(message)
            page.locator('[data-tab="history"]').click()
            expect(page.locator("#extra [data-batch]")).to_be_visible()
            page.locator('[data-tab="settings"]').click()
            expect(page.locator("#extra #retain")).to_be_visible()
        assert not errors, errors
    browser.close()
