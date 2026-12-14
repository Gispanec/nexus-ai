"""Optional integration check against the built SPA with an isolated SQLite DB.

Run after npm run build. Requires Playwright Python, a Chromium binary, and
backend/requirements.txt. No external model, cloud account or real token used.
"""
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time

import httpx
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def exercise(pw, url, token, _worker_token):
    browser = pw.chromium.launch(executable_path=os.getenv("NEXUS_TEST_CHROMIUM"))
    page = browser.new_page(viewport={"width": 1440, "height": 930})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
    page.set_default_timeout(7000)

    def button(label):
        page.get_by_role("button", name=label, exact=True).first.click()

    def field(name, value):
        page.locator(f'[name="{name}"]').first.fill(value)

    def shot(name):
        if os.environ.get("NEXUS_TEST_SCREENSHOTS") == "1":
            (ROOT / ".pw-local").mkdir(exist_ok=True)
            page.screenshot(path=ROOT / ".pw-local" / f"{name}.png")

    def ready():
        page.locator("dialog").wait_for(state="detached")

    def text(value):
        page.get_by_text(value, exact=True).first.wait_for()

    def login():
        page.goto(url)
        field("token", token)
        button("Войти")
        text("Обзор")

    try:
        page.goto(url)
        page.locator('[name="token"]').wait_for()
        shot("login")
        login()
        button("Новый проект")
        field("name", "Проверка интерфейса")
        field("goal", "Получить статистику текста")
        button("Сохранить")
        ready()
        button("Новая задача")
        field("title", "Проверить текст")
        field("text", "Проверка очереди и статистики")
        page.locator('[name="approval"]').check()
        page.locator('[name="review"]').check()
        button("Создать задачу")
        ready()
        text("Согласование")
        shot("tasks")
        page.get_by_text("Проверить текст", exact=True).click()
        button("Разрешить")
        ready()
        text("Проверка")
        page.get_by_text("Проверить текст", exact=True).click()
        assert '"characters"' in page.locator('dialog').inner_text()
        button("Принять")
        ready()
        text("Готово")
        button("Агенты")
        button("Новый агент")
        field("name", "Счётчик")
        page.locator('[name="provider"]').select_option("builtin")
        page.locator('[name="model"]').select_option("stats")
        button("Сохранить")
        ready()
        text("Счётчик")
        button("Команды")
        button("Новая команда")
        field("name", "Команда проверки")
        page.get_by_label("Счётчик").check()
        button("Сохранить")
        ready()
        text("Команда проверки")
        button("База знаний")
        button("Новая запись")
        field("title", "Тестовая запись")
        field("body", "Текст <b>без HTML</b>")
        button("Сохранить")
        ready()
        page.get_by_text("Тестовая запись", exact=True).click()
        text("Текст <b>без HTML</b>")
        button("Изменить")
        field("tags", "А, Б")
        button("Сохранить")
        ready()
        text("#Б")
        button("Чат проекта")
        field("text", "Заметка")
        button("Отправить")
        text("Заметка")
        button("Процессы")
        button("Новый процесс")
        page.get_by_label("Название процесса").fill("Верхний регистр")
        page.get_by_label("Начальный текст").fill("проверка")
        page.get_by_label("Тип узла").select_option("save")
        button("Добавить узел")
        page.wait_for_timeout(400)
        shot("editor")
        button("Сохранить")
        button("Запустить")
        text("Результат")
        assert "ПРОВЕРКА" in page.locator("pre").first.inner_text()
        assert page.locator(".flow-step.s-done").count() == 4
        shot("run")
        button("Назад")
        button("Таймер")
        page.locator('[name="enabled"]').check()
        button("Сохранить")
        ready()
        page.get_by_text("Следующий запуск:").wait_for()
        button("Таймер")
        page.locator('[name="enabled"]').uncheck()
        button("Сохранить")
        ready()
        text("Таймер выключен")
        button("События")
        text("Журнал событий")
        button("Ресурсы")
        button("Создать копию")
        text("Резервная копия создана")
        button("Обзор")
        text("Активные проекты")
        shot("overview")
        page.keyboard.press("Control+k")
        page.locator("dialog input").fill("проверить")
        page.locator("dialog .result").first.click()
        text("Результат")
        button("Закрыть")
        button("Сменить тему")
        button("English")
        button("Overview")
        text("Active projects")
        page.set_viewport_size({"width": 360, "height": 780})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        shot("mobile")
        button("Menu")
        page.locator("dialog").get_by_role("button", name="Tasks", exact=True).click()
        ready()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        shot("mobile_board")
        assert not errors, errors
        assert token not in page.evaluate("JSON.stringify([localStorage,sessionStorage])")
        page.reload()
        page.locator('[name="token"]').wait_for()
        print("PASS: owner UI, worker queue, approval/review, catalog, knowledge, chat, flow, backup, search, mobile, session")
    except Exception:
        shot("error")
        print("Page/API errors:", errors)
        print("UI alerts:", page.get_by_role("alert").all_text_contents())
        raise
    finally:
        browser.close()


def run(scenario=exercise):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    owner_token, worker_token = secrets.token_hex(32), secrets.token_hex(32)
    with tempfile.TemporaryDirectory() as directory:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NEXUS_", "OPENAI_"))}
        env.update(PYTHONPATH=str(ROOT.parent / "backend"), PYTHONDONTWRITEBYTECODE="1",
                   NEXUS_WORKER_TOKEN=worker_token, NEXUS_API_URL=url, NEXUS_PORT=str(port), NEXUS_POLL_SECONDS="0.2")
        api = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "nexus.api:app", "--port", str(port), "--no-access-log"],
            env=dict(env, NEXUS_OWNER_TOKEN=owner_token, NEXUS_DB=str(Path(directory) / "test.sqlite")),
        )
        worker = None
        try:
            for _ in range(60):
                try:
                    if httpx.get(url + "/api/health", trust_env=False).status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("test API did not start")
            worker = subprocess.Popen([sys.executable, "-m", "nexus.worker"], env=env)
            with sync_playwright() as pw:
                scenario(pw, url, owner_token, worker_token)
        finally:
            for process in (worker, api):
                if process is not None:
                    process.terminate()
                    process.wait(timeout=10)


if __name__ == "__main__":
    run()
