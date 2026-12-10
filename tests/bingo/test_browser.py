import threading
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from minisweagent.bingo.browser import BrowserConfig, BrowserTool


class PageHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9000/")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"""
            <title>Fixture</title><input aria-label="Name"><button>Save</button><p></p>
            <script>
            document.querySelector('button').onclick = () => {
                document.querySelector('p').textContent = document.querySelector('input').value;
                console.error('fixture log');
            };
            </script>
        """)


def test_browser_fills_clicks_and_reads_errors_from_local_application():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        executable = Path(runtime.chromium.executable_path)
        if not executable.exists() and not list(executable.parent.parent.parent.glob("chromium_headless_shell-*")):
            pytest.skip("Playwright Chromium is not installed")

    with ThreadingHTTPServer(("127.0.0.1", 0), PageHandler) as server, ExitStack() as stack:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(server.shutdown)
        browser = BrowserTool(BrowserConfig(origin=f"http://127.0.0.1:{server.server_port}"), stack)
        with pytest.raises(ValueError, match="configured local origin"):
            browser.execute("open", "http://127.0.0.1:9000/", None, None)
        assert "Name" in browser.execute("open", "/", None, None)["snapshot"]
        browser.execute("fill", "", "input", "Ada")
        assert "Ada" in browser.execute("click", "", "button", None)["snapshot"]
        assert "error: fixture log" in browser.execute("console", None, None, None)["console"]
        with pytest.raises(ValueError, match="HTTP 403"):
            browser.execute("open", "/redirect", None, None)
