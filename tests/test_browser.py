"""The real page in a real Chrome, with a scripted model. Catches what API tests cannot: broken scripts and CSP."""
import socket
import threading
import time

import pytest
import uvicorn
from google.genai import types as T
from playwright.sync_api import sync_playwright
from test_app import call, chunk, script

from app import db, main

BUSY, IDLE = "#send[aria-label=停止]", "#send[aria-label=送出]"


@pytest.fixture
def page(data):
    db.close()  # the app opens its own pool
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(main.app, port=port, log_config=None, timeout_graceful_shutdown=2))
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome")
            page = browser.new_page(viewport={"width": 1360, "height": 860})
            page.set_default_timeout(8000)
            page.errors = []
            page.on("pageerror", lambda e: page.errors.append(str(e)))
            page.goto(f"http://localhost:{port}")
            page.wait_for_selector(".hello")
            yield page
            browser.close()
    finally:
        server.should_exit = True
        thread.join(10)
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
