from collections import deque
from contextlib import ExitStack
from typing import Literal
from urllib.parse import urljoin, urlsplit

from pydantic import Field, model_validator

from minisweagent.bingo.web import ToolArguments


class BrowserAction(ToolArguments):
    """Operate the configured local development site. Use snapshot to inspect controls and console for page errors."""

    operation: Literal["open", "snapshot", "click", "fill", "console", "reload"]
    url: str | None = Field(default=None, max_length=2048, description="Local URL or path for open.")
    selector: str | None = Field(default=None, max_length=500, description="CSS selector for click or fill.")
    text: str | None = Field(default=None, max_length=4000, description="Text to enter for fill.")

    @model_validator(mode="after")
    def validate_arguments(self):
        if self.operation == "open" and not self.url:
            raise ValueError("open requires url")
        if self.operation in {"click", "fill"} and not self.selector:
            raise ValueError("click and fill require selector")
        if self.operation == "fill" and self.text is None:
            raise ValueError("fill requires text")
        return self


class BrowserConfig(ToolArguments):
    origin: str | None = None
    timeout_ms: int = Field(default=8000, ge=100, le=30000)


def _local_origin(url: str) -> tuple:
    parts = urlsplit(url)
    if (
        parts.scheme != "http"
        or parts.hostname not in {"127.0.0.1", "::1"}
        or parts.port is None
        or parts.username is not None
    ):
        raise ValueError("Use the configured loopback HTTP origin, such as http://127.0.0.1:8000.")
    return parts.scheme, parts.hostname, parts.port


class BrowserTool:
    def __init__(self, config: BrowserConfig, stack: ExitStack):
        self.config = config
        self.stack = stack
        self.page = None
        self.logs = deque(maxlen=25)
        if config.origin:
            self.origin = _local_origin(config.origin)
            parts = urlsplit(config.origin)
            if parts.path not in {"", "/"} or parts.query or parts.fragment:
                raise ValueError("Browser origin can only contain the scheme, IP address, and port.")

    def _check_url(self, url: str) -> None:
        if _local_origin(url) != self.origin:
            raise ValueError("Browser access is limited to the configured local origin.")

    def _route(self, route) -> None:
        from playwright.sync_api import Error

        try:
            self._check_url(route.request.url)
            response = route.fetch(max_redirects=0, timeout=self.config.timeout_ms)
            if 300 <= response.status < 400 and response.headers.get("location"):
                route.fulfill(status=403, body="Bingo browser blocks redirects.")
            else:
                route.fulfill(response=response)
        except (ValueError, Error):
            route.abort()

    def _open_page(self):
        from playwright.sync_api import sync_playwright

        with ExitStack() as setup:
            playwright = setup.enter_context(sync_playwright())
            browser = playwright.chromium.launch()
            setup.callback(browser.close)
            context = browser.new_context(accept_downloads=False, service_workers="block")
            setup.callback(context.close)
            context.route("**/*", self._route)
            context.route_web_socket("**/*", lambda socket: socket.close())
            page = context.new_page()
            page.set_default_timeout(self.config.timeout_ms)
            page.on("console", lambda message: self.logs.append(f"{message.type}: {message.text[:400]}"))
            page.on("pageerror", lambda error: self.logs.append(f"pageerror: {str(error)[:400]}"))
            self.stack.enter_context(setup.pop_all())
        return page

    def execute(self, operation: str, url: str | None, selector: str | None, text: str | None) -> dict:
        if not self.config.origin:
            raise ValueError("Configure bingo.browser.origin with a local development site to use the browser.")
        if operation == "open":
            url = urljoin(self.config.origin + "/", url)
            self._check_url(url)
        elif self.page is None:
            raise ValueError("Open the local site before using this browser operation.")
        try:
            from playwright.sync_api import Error
        except ImportError as exc:
            raise ValueError("Install the Bingo browser extra and Playwright Chromium.") from exc
        try:
            if self.page is None:
                self.page = self._open_page()
            page = self.page
            if operation == "console":
                return {"url": page.url, "console": list(self.logs)}
            if operation in {"open", "reload"}:
                response = (
                    page.goto(url, wait_until="domcontentloaded")
                    if operation == "open"
                    else page.reload(wait_until="domcontentloaded")
                )
                if response is not None and not response.ok:
                    raise ValueError(f"Browser navigation returned HTTP {response.status}.")
            elif operation == "click":
                page.locator(f"css={selector}").click()
            elif operation == "fill":
                page.locator(f"css={selector}").fill(text)
            return {"url": page.url, "title": page.title(), "snapshot": page.locator("body").aria_snapshot()[:8000]}
        except Error as exc:
            raise ValueError(f"Browser {operation} failed: {str(exc).splitlines()[0][:300]}") from exc
