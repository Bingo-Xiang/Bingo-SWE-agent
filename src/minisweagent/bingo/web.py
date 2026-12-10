import ipaddress
import json
import os
import re
import socket
import ssl
from pathlib import Path
from urllib.parse import quote, urlencode, urljoin, urlsplit

import urllib3
from pydantic import BaseModel, ConfigDict, Field

from minisweagent.bingo.web_html import page_text


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WebSearch(ToolArguments):
    """Search trusted documentation sources for public information. Never include private code or credentials."""

    query: str = Field(min_length=1, max_length=400)
    limit: int = Field(default=5, ge=1, le=10)


class WebRead(ToolArguments):
    """Read text from an HTTPS documentation URL returned by web_search or supplied by the user."""

    url: str = Field(min_length=1, max_length=2048)


class WebConfig(ToolArguments):
    hosts: list[str] = ["docs.python.org", "playwright.dev"]
    max_chars: int = Field(default=8000, ge=256, le=30000)
    snapshot: Path | None = None


class WebDocument(ToolArguments):
    url: str
    title: str
    text: str


class WebTools:
    def __init__(self, config: WebConfig):
        self.config = config
        self.hosts = {host.lower() for host in config.hosts}
        if any(not host or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789.-" for c in host) for host in self.hosts):
            raise ValueError("Web hosts must be plain DNS hostnames.")
        self.documents = None
        if config.snapshot:
            rows = json.loads(config.snapshot.read_text(encoding="utf-8"))
            pages = [WebDocument.model_validate(row) for row in rows]
            self.documents = {page.url: page for page in pages}

    def search(self, query: str, limit: int) -> list[dict]:
        if self.documents is not None:
            terms = set(re.findall(r"\w+", query.lower()))
            matches = []
            for page in self.documents.values():
                if score := len(terms.intersection(re.findall(r"\w+", f"{page.title} {page.text}".lower()))):
                    matches.append((score, page))
            return [
                {"title": page.title, "url": page.url, "snippet": page.text[:500]}
                for _, page in sorted(matches, key=lambda match: match[0], reverse=True)[:limit]
            ]
        token = os.environ.get("BRAVE_SEARCH_API_KEY")
        if not self.hosts or not token:
            raise ValueError("Set BRAVE_SEARCH_API_KEY and configure bingo.web.hosts for live search.")
        sites = " OR ".join(f"site:{host}" for host in sorted(self.hosts))
        params = urlencode({"q": f"({query}) ({sites})", "count": limit})
        pool = urllib3.HTTPSConnectionPool("api.search.brave.com", timeout=10, retries=False)
        try:
            response = pool.request(
                "GET",
                f"/res/v1/web/search?{params}",
                redirect=False,
                headers={"Accept": "application/json", "X-Subscription-Token": token},
            )
            if response.status != 200:
                raise ValueError(f"Search provider returned HTTP {response.status}.")
            return [
                {"title": row["title"][:250], "url": row["url"], "snippet": row.get("description", "")[:500]}
                for row in response.json().get("web", {}).get("results", [])
                if urlsplit(row["url"]).hostname in self.hosts
            ][:limit]
        finally:
            pool.close()

    def read(self, url: str) -> dict:
        if self.documents is not None:
            if url not in self.documents:
                raise ValueError("This URL is not present in the configured documentation snapshot.")
            return {"url": url, "text": self.documents[url].text[: self.config.max_chars]}
        for _ in range(4):
            target = urlsplit(url)
            host = target.hostname
            if (
                target.scheme != "https"
                or host not in self.hosts
                or target.username is not None
                or target.port not in (None, 443)
            ):
                raise ValueError("Only HTTPS documentation URLs on configured Web hosts are allowed.")
            path = quote(target.path or "/", safe="/%:@!$&'()*+,;=~")
            if target.query:
                path += "?" + quote(target.query, safe="%/:?@!$&'()*+,;=~")
            address = _public_address(host)
            pool = urllib3.HTTPSConnectionPool(
                f"[{address}]" if ":" in address else address,
                server_hostname=host,
                assert_hostname=host,
                ssl_context=ssl.create_default_context(),
                timeout=10,
                retries=False,
            )
            try:
                response = pool.request(
                    "GET",
                    path,
                    headers={"Host": host, "Accept-Encoding": "identity"},
                    redirect=False,
                    preload_content=False,
                )
                if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                    url = urljoin(url, response.headers["Location"])
                    continue
                if response.status != 200:
                    raise ValueError(f"Page returned HTTP {response.status}.")
                mime = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if mime not in {"text/html", "text/plain", "text/markdown", "application/xhtml+xml"}:
                    raise ValueError("Only HTML and text pages are supported.")
                payload = response.read(512 * 1024 + 1, decode_content=False)
                if len(payload) > 512 * 1024 or response.headers.get("Content-Encoding", "identity") != "identity":
                    raise ValueError("Page exceeded the supported size or encoding.")
                return {
                    "url": url,
                    "text": _page_text(payload.decode("utf-8", errors="replace"), mime)[: self.config.max_chars],
                }
            finally:
                pool.close()
        raise ValueError("Page exceeded the redirect limit.")


def _public_address(host: str) -> str:
    addresses = list(dict.fromkeys(item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)))
    parsed = [ipaddress.ip_address(address) for address in addresses]
    if not parsed or any(not address.is_global or address.is_multicast for address in parsed):
        raise ValueError("Web host must resolve to public addresses.")
    return next((address for address in addresses if ":" not in address), addresses[0])


def _page_text(value: str, mime: str) -> str:
    if mime in {"text/plain", "text/markdown"}:
        return value.strip()
    return page_text(value)
