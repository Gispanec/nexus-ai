"""Offline browser check. Real owner API and queue, fixture credentials, no model calls."""
import os
import time
from urllib.parse import quote

import httpx
from playwright.sync_api import expect

from browser_smoke import ROOT, run


def exercise(pw, url, token, worker_token):
    browser = pw.chromium.launch(executable_path=os.getenv("NEXUS_TEST_CHROMIUM"))
    context = browser.new_context(viewport={"width": 1440, "height": 930})
    page = context.new_page()
    page.set_default_timeout(9000)
    page.add_init_script("window.open = () => null")  # inspect fallback link; never navigate to it
    errors, probes, starts = [], [], []
    actions, online = [], []
    status = dict(connected=False, plan_enabled=False, active_id=None, accounts=[], armed=False,
                  paused=False, policy_revision=7, redirect_uri=url + "/auth/callback", codex_available=False,
                  codex_status="codex_disabled", daily_request_cap=24, requests_today=0,
                  active_attempts=0, local_concurrency=2, project_daily_request_cap=8)
    account = dict(id="fixture", label="Test fixture", connected=True, plan_enabled=False)
    base = url + "/api/connections/chatgpt"

    def fixture(route):
        request = route.request
        if not request.url.startswith(url + "/"):
            errors.append("unexpected egress")
            return route.abort()
        if online and request.url.endswith("/tasks") and request.method == 'GET':
            return route.fulfill(json=online)
        if request.url.endswith("/tasks/fixture-online/actions"):
            action = request.post_data_json
            actions.append(action)
            online[0]["payload"]["nexus_connection"] = action.get("connection")
            if action["action"] == "approve":
                online[0]["state"] = "queued"
            return route.fulfill(json=online[0])
        if not request.url.startswith(base):
            return route.continue_()
        assert request.headers.get("authorization") == "Bearer " + token
        path = request.url[len(base):]
        if path == "/start":
            starts.append(request.post_data_json)
            target = "https://auth.openai.com/api/accounts/authorize?redirect_uri=" + quote(status["redirect_uri"], safe="")
            return route.fulfill(json={"authorize_url": target})
        if path == "/models":
            assert status["plan_enabled"]
            return route.fulfill(json={"models": [
                {"id": "fixture-A", "reasoning_efforts": ["test-low"]},
                {"id": "fixture-B", "reasoning_efforts": None}]})
        if path == "/arm":
            body = request.post_data_json
            assert not body["confirmed"] or (body["generation"] == "test-generation" and
                                             body["policy_revision"] == status["policy_revision"])
            status["policy_revision"] += 1
            status["armed"] = body["confirmed"]
        if path == "/probe":
            assert status["armed"]
            probes.append(request.post_data_json)
            status["requests_today"] += 1
            return route.fulfill(json=dict(provider="chatgpt_plan", model="fixture-A",
                                            text="Browser fixture OK", usage_status="unavailable"))
        if path == "/disconnect":
            assert request.post_data_json == {"account_id": account["id"]}
            account["connected"] = False
            status.update(connected=False, plan_enabled=False, armed=False, generation=None, active_id=None)
            return route.fulfill(json={**status, "revoked": False})
        return route.fulfill(json=status)

    def button(label):
        return page.get_by_role("button", name=label, exact=True).first

    def capture(name):
        if os.getenv("NEXUS_TEST_SCREENSHOTS") == "1":
            (ROOT / ".pw-local").mkdir(exist_ok=True)
            page.screenshot(path=ROOT / ".pw-local" / (name + ".png"))

    def text(label):
        page.get_by_text(label, exact=True).first.wait_for()

    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
    context.route("**/*", fixture)
    owner = httpx.Client(base_url=url + "/api/", headers={"Authorization": "Bearer " + token}, trust_env=False)
    worker = httpx.Client(base_url=url + "/api/worker/", headers={"Authorization": "Bearer " + worker_token}, trust_env=False)

    def claim(agent):
        for _ in range(55):
            task = worker.post("claim", json={"worker_id": agent["name"], "model_enabled": True,
                                            "agent_id": agent["id"]}).raise_for_status().json()
            if task:
                assert task["agent"]["model"] == agent["model"]
                return task
            time.sleep(0.1)
        raise AssertionError("expected a claimable task")

    def finish(task, reply):
        worker.post("tasks/" + task["id"] + "/complete",
                    json={"token": task["token"], "result": {"text": reply}}).raise_for_status()

    try:
        project = owner.post("projects", json={"name": "Проверка шаблона"}).raise_for_status().json()
        agents = [owner.post("agents", json={"name": "agent-" + i, "model": "fixture-" + i,
                   "provider": "ollama", "project_id": project["id"]}).raise_for_status().json()
                  for i in ("A", "B", "C")]
        page.goto(url)
        page.locator('[name="token"]').fill(token)
        button("Войти").click()
        button("Подключения").click()
        text("Не подключён")
        button("Continue with ChatGPT").click()
        page.locator("a[data-oai-siwc-button]").wait_for()
        assert starts == [{}]
        status.update(connected=True, active_id=account["id"], accounts=[account], generation="identity")
        button("Обновить").click()
        text("Только вход")
        assert not page.locator('[name="model"]').count()
        account["plan_enabled"] = True
        status.update(plan_enabled=True, generation="test-generation")
        button("Обновить").click()
        button("Понятно").click()
        expect(button("Разрешить запросы")).to_be_disabled()
        expect(button("Проверить модель")).to_be_disabled()
        page.get_by_role("checkbox").check()
        button("Разрешить запросы").click()
        text("Запросы разрешены")
        model, effort = page.locator('[name="model"]'), page.locator('[name="reasoning"]')
        model.select_option("fixture-A")
        effort.select_option("test-low")
        model.select_option("fixture-B")
        expect(effort).to_be_disabled()
        expect(effort).to_have_value("")
        model.select_option("fixture-A")
        effort.select_option("test-low")
        page.once("dialog", lambda dialog: dialog.dismiss())
        button("Проверить модель").click()
        assert not probes
        page.once("dialog", lambda dialog: dialog.accept())
        button("Проверить модель").click()
        text("Browser fixture OK")
        assert probes == [{"generation": "test-generation", "model": "fixture-A", "reasoning": "test-low"}]
        capture("connections-fixture")
        button("Создать агента").click()
        expect(page.locator('[name="provider"]')).to_have_value("chatgpt_plan")
        assert page.locator('option[value="codex"]').evaluate('node => node.disabled')
        page.locator('[name="name"]').fill("Fixture plan")
        model.select_option("fixture-A")
        effort.select_option("test-low")
        page.locator("dialog summary").first.click()
        page.locator('input[value="checkpoint"]').check()
        capture("agent-fixture")
        button("Сохранить").click()
        text("Fixture plan")
        agent = next(a for a in owner.get("agents").json() if a["name"] == "Fixture plan")
        assert agent["provider"] == "chatgpt_plan" and agent["reasoning"] == "test-low"
        assert agent["config"]["tools"] == ["checkpoint"]
        online.append(dict(id="fixture-online", title="Fixture approval", state="approval",
                        agent_id=agent["id"], priority=50, attempts=0, max_attempts=1,
                        payload={"kind": "agent", "prompt": "Fixture",
                                 "nexus_connection": {"account_id": "fixture", "generation": "old"}}))
        button("Задачи").click()
        page.get_by_text("Fixture approval", exact=True).click()
        expect(button("Разрешить")).to_be_disabled()
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_role("button", name="Привязать к аккаунту").click()
        page.locator("dialog").wait_for(state="detached")
        page.get_by_text("Fixture approval", exact=True).click()
        button("Разрешить").click()
        page.locator("dialog").wait_for(state="detached")
        assert actions == [{"action": name, "connection": {"account_id": "fixture", "generation": "test-generation"}}
                           for name in ("rebind", "approve")]
        online.clear()
        button("Подключения").click()
        button("Приостановить запросы").click()
        text("Запросы на паузе")
        page.once("dialog", lambda dialog: dialog.accept())
        button("Отключить").click()
        text("Не подключён")
        button("Continue with ChatGPT").click()
        page.locator("a[data-oai-siwc-button]").wait_for()
        assert starts[-1] == {"account_id": "fixture"}
        button("Процессы").click()
        button("Два решения и аудит").click()
        page.locator('[name="brief"]').fill("Test brief")
        for i, agent in enumerate(agents):
            page.locator("dialog select").nth(i).select_option(agent["id"])
        capture("dag-template")
        button("Сохранить без запуска").click()
        assert owner.get("projects/" + project["id"] + "/runs").json() == []
        # Real queue/lease/approval/review lifecycle using fixture replies, not LLM inference.
        button("Запустить").click()
        page.locator(".flow-step.s-approval").first.wait_for()
        button("Задачи").click()
        page.locator(".task").first.click()
        button("Разрешить").click()
        # Let the dedicated built-in worker finish the approval's inert checksum job.
        for _ in range(60):
            pending = owner.get("projects/" + project["id"] + "/tasks").raise_for_status().json()
            if sum(t["state"] == "queued" and bool(t["agent_id"]) for t in pending) == 2:
                break
            time.sleep(0.1)
        first, second = claim(agents[0]), claim(agents[1])
        assert first["payload"]["inputs"] == second["payload"]["inputs"] == {"brief": "Test brief"}
        finish(first, "Answer A")
        finish(second, "Answer B")
        audit = claim(agents[2])
        assert audit["payload"]["inputs"] == {
            "brief": "Test brief", "first": {"text": "Answer A"}, "second": {"text": "Answer B"}}
        finish(audit, "Final fixture result")
        button("Обновить").click()
        page.locator(".task").filter(has_text="/ Аудит").click()
        button("Принять").click()
        button("Процессы").click()
        page.locator("button.line").filter(has_text="Два решения").click()
        text("Результат")
        assert "Final fixture result" in page.locator("pre").first.inner_text()
        capture("dag-completed")
        button("Чат проекта").click()
        button("Новый диалог").click()
        page.locator('[name="dialog"]').fill("Test-dialog_1")
        button("Открыть").click()
        page.get_by_label("Адресат").select_option(agents[0]["id"])
        page.get_by_role("checkbox", name="Создать задачу").check()
        page.locator('[name="text"]').fill("Fixture prompt")
        page.locator('[name="attachment"]').set_input_files(
            {"name": "brief.md", "mimeType": "text/markdown", "buffer": b"Document content"})
        button("Отправить").click()
        text("Fixture prompt")
        request = claim(agents[0])
        assert "Document content" in request["payload"]["prompt"]
        finish(request, "Fixture reply")
        button("Обновить").click()
        text("Fixture reply")
        capture("dialog-fixture")
        page.get_by_label("Диалог", exact=True).select_option("general")
        text("Начните с сообщения")
        assert not page.get_by_text("Fixture reply", exact=True).count()
        button("English").click()
        button("Connections").click()
        text("Not connected")
        page.set_viewport_size({"width": 360, "height": 780})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        capture("connections-mobile")
        storage = page.evaluate("JSON.stringify([localStorage, sessionStorage])")
        assert all(secret not in storage for secret in (token, worker_token, "test-generation", "fixture"))
        assert not errors, errors
        print("PASS: offline connection fixtures, arming, test request, pause/reconnect, catalog, "
              "agent tools, expected bindings; real dialog attachment and approval → parallel queue → review DAG, desktop/mobile")
    except Exception:
        capture("connections-error")
        print("Page/API errors:", errors)
        print("UI alerts:", page.get_by_role("alert").all_text_contents())
        raise
    finally:
        owner.close()
        worker.close()
        browser.close()


if __name__ == "__main__":
    run(exercise)
