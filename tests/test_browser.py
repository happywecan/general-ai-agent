"""The real page in a real Chrome, with a scripted model. Catches what API tests cannot: broken scripts and CSP."""
import asyncio

import pytest
from fake_idp import IdP, free_port, serve
from google.genai import types as T
from playwright.sync_api import sync_playwright
from test_app import call, chunk, script

from app import config, connectors, db, llm, main, turns

BUSY, IDLE = "#send[aria-label=停止]", "#send[aria-label=送出]"


@pytest.fixture
def chrome():
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        yield browser
        browser.close()


def open_page(browser, url):
    page = browser.new_page(viewport={"width": 1360, "height": 860})
    page.set_default_timeout(8000)
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.goto(url)
    return page


@pytest.fixture
def page(data, chrome):
    db.close()  # the app opens its own pool
    port = free_port()
    with serve(main.app, port):
        page = open_page(chrome, f"http://localhost:{port}")
        page.wait_for_selector(".hello")
        yield page
        page.close()
    db.init()  # the data fixture closes it


def answers(page, n):
    """Waits until the n-th model call of the script has been answered."""
    page.wait_for_selector(f".msg .md:has-text('answer{n}')")
    page.wait_for_selector(IDLE)


def test_chat_edit_regenerate_and_share(page, monkeypatch):
    script(monkeypatch, *[[chunk(T.Part(text=f"answer{i}"))] for i in range(1, 9)])
    page.fill("#input", "first")
    page.press("#input", "Enter")
    answers(page, 1)
    page.locator(".regen").last.click()
    answers(page, 2)
    page.click("[aria-label=上一個版本]")
    answers(page, 1)
    page.click("[aria-label=下一個版本]")
    answers(page, 2)
    page.hover(".msg.user")
    page.click(".msg.user [aria-label=編輯]")
    page.fill(".editing textarea", "changed")
    page.click(".editing .solid")
    answers(page, 3)
    assert page.locator(".bubble").all_inner_texts() == ["changed"] and page.locator(".msg .md").count() == 1
    page.reload()
    answers(page, 3)
    page.click("#share-open")
    page.click("#share-body .solid")
    page.goto(page.inner_text("#share-body code"))
    page.wait_for_selector("#shared .md")
    assert "changed" in page.inner_text("#shared") and page.errors == []


def test_preview_cannot_reach_the_app_or_the_network(page, monkeypatch):
    script(monkeypatch, [chunk(call("write_document", filename="p.html", content="<h1>hi</h1><script>window.ran=1</script>"))],
           [chunk(T.Part(text="answer2"))])
    page.fill("#input", "make a page")
    page.press("#input", "Enter")
    answers(page, 2)
    page.frame_locator("#canvas iframe").locator("h1").wait_for()
    frame = page.frames[-1]
    assert frame.evaluate("window.ran") == 1 and frame.evaluate("self.origin") == "null"
    assert frame.evaluate("fetch('/api/conversations').then(() => 'open', () => 'blocked')") == "blocked"
    assert frame.evaluate("(() => { try { return parent.document.title } catch { return 'blocked' } })()") == "blocked"
    asked = []
    page.on("request", lambda r: asked.append(r.url))
    frame.evaluate("location.href = 'https://example.com/?leak=1'")
    page.wait_for_timeout(500)
    assert not any("example.com" in u for u in asked if page.frames[-1].url == u)
    assert not page.frames[-1].url.startswith("https://example.com")


def test_every_panel_opens(page, monkeypatch):
    for tab in ("connectors", "knowledge", "extensions", "schedules", "memory"):
        page.click(f"aside [data-tab={tab}]")
        page.wait_for_selector("#pane h2")
        assert page.inner_text("#settings-error") == ""
        page.click("#settings-close")
    page.on("dialog", lambda d: d.accept("Alpha"))
    page.click("#project-new")
    page.fill("#project-instructions", "Use euros")
    page.click(".project .solid >> nth=0")
    seen = script(monkeypatch, [chunk(T.Part(text="answer1"))])
    page.fill("#input", "hello")
    page.press("#input", "Enter")
    answers(page, 1)
    assert page.locator(".project").count() == 0
    assert "Use euros" in seen[0]["system"] and page.errors == []


def test_reload_and_restart_in_the_middle_of_an_answer(page, monkeypatch):
    gate = {"open": False}

    async def stream(*_, **__):
        yield chunk(T.Part(text="begin "))
        while not gate["open"]:
            await asyncio.sleep(0.02)
        yield chunk(T.Part(text="end"))
    monkeypatch.setattr(llm, "stream", stream)
    page.fill("#input", "hi")
    page.press("#input", "Enter")
    page.wait_for_selector(".msg .md:has-text('begin')")
    page.reload()
    page.wait_for_selector(".msg .md:has-text('begin')")  # joined the running turn
    [run] = turns.running.values()
    loop = run.task.get_loop()

    async def restart():
        await turns.suspend_all()
        turns.resume_all()
    asyncio.run_coroutine_threadsafe(restart(), loop).result(5)
    page.wait_for_timeout(1200)
    gate["open"] = True
    page.wait_for_selector(".msg .md:has-text('begin end')")
    page.wait_for_selector(IDLE)
    assert page.locator(".msg .md").count() == 1 and page.locator(".bubble").count() == 1 and page.errors == []


def test_build_and_use_an_agent(page, monkeypatch):
    page.click("#agent-new")
    page.fill(".project input >> nth=0", "Reviewer")
    page.fill(".project textarea", "BE STRICT")
    page.uncheck(".checks input[value=python]")
    page.click(".project .solid")
    page.wait_for_selector("text=專屬文件")
    assert not page.is_visible("#composer")
    page.click("text=開始對話")
    seen = script(monkeypatch, [chunk(T.Part(text="answer1"))])
    page.fill("#input", "go")
    page.press("#input", "Enter")
    answers(page, 1)
    assert "BE STRICT" in seen[0]["system"] and "run_python" not in seen[0]["tools"]
    assert page.inner_text("#agent-name") == "Reviewer" and page.errors == []


def test_login_page_and_logout(data, chrome, monkeypatch):
    db.close()
    idp, port = IdP(), free_port()
    base = f"http://localhost:{port}"
    for key, value in {"SECRET_KEY": "k" * 64, "PUBLIC_URL": base, "GOOGLE_CLIENT_ID": "g", "GOOGLE_CLIENT_SECRET": "s",
                       "GOOGLE_ALLOWED_DOMAINS": {"corp.example"},
                       "GOOGLE_METADATA_URL": idp.url + "/.well-known/openid-configuration"}.items():
        monkeypatch.setattr(config, key, value)
    idp.user = {"sub": "1", "hd": "evil.example", "name": "Eve"}
    with serve(idp.app, idp.port), serve(main.app, port):
        page = open_page(chrome, base)
        page.click("text=使用 Google 登入")
        page.wait_for_selector("text=不在允許的範圍內")
        idp.user = {"sub": "1", "hd": "corp.example", "name": "Ann", "email": "ann@corp.example"}
        page.click("text=使用 Google 登入")
        page.wait_for_selector(".hello")
        page.click("aside [data-tab=memory]")
        page.wait_for_selector("#pane >> text=ann@corp.example")
        page.click("text=登出")
        page.wait_for_selector("text=使用 Google 登入")
        page.goto(base)
        page.wait_for_selector("text=使用 Google 登入")
        assert page.errors == []
        page.close()
    db.init()


def test_connect_with_one_click(page, monkeypatch):
    for key, value in {"SECRET_KEY": "k" * 64, "GITHUB_CLIENT_ID": "i", "GITHUB_CLIENT_SECRET": "s",
                       "PUBLIC_URL": page.url.split("/#")[0].rstrip("/")}.items():
        monkeypatch.setattr(config, key, value)
    asked = []

    async def authorize(row, session_id):
        asked.append(row["catalog"])
        return "https://provider.example/consent"
    monkeypatch.setattr(connectors, "authorize", authorize)
    page.route("https://provider.example/**", lambda r: r.fulfill(content_type="text/html", body="<h1>CONSENT</h1>"))
    page.click("aside [data-tab=connectors]")
    page.locator(".grid .card", has_text="GitHub 官方").get_by_text("連接", exact=True).click()
    page.wait_for_selector("text=CONSENT")
    assert asked == ["github"] and page.errors == []
