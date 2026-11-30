"""Safe page fetching (runtime guardrail ``ssrf_guard``).

- Only http(s). Every address the host resolves to must be public, so pages
  cannot make the worker call internal services or cloud metadata endpoints.
- Redirects are followed by hand, at most 3, and each hop is checked again.
- Size and time are capped; only text-like content types are read.
- Main text is extracted with trafilatura (in a thread, it is synchronous).
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from app.tools import fake_web

MAX_REDIRECTS = 3
TEXT_TYPES = ("text/html", "application/xhtml+xml", "text/plain", "text/markdown")

Resolver = Callable[[str, int], Awaitable[list[str]]]


class UnsafeURL(Exception):
    pass


class FetchError(Exception):
    pass


@dataclass(frozen=True)
class FetchedPage:
    url: str
    final_url: str
    title: str | None
    text: str
    content_hash: str


async def system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def assert_public_url(url: str, resolver: Resolver = system_resolver) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UnsafeURL(f"only http(s) URLs with a host are allowed: {url}")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        addresses = await resolver(parts.hostname, port)
    except OSError as exc:
        raise FetchError(f"cannot resolve {parts.hostname}: {exc}") from exc
    if not addresses:
        raise FetchError(f"{parts.hostname} has no addresses")
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        if not ip.is_global:
            raise UnsafeURL(f"{parts.hostname} resolves to a non-public address ({ip})")


def _extract(html_text: str) -> tuple[str, str | None]:
    import trafilatura

    text = trafilatura.extract(html_text, include_comments=False, include_tables=True) or ""
    metadata = trafilatura.extract_metadata(html_text)
    return text, (metadata.title if metadata else None)


class Fetcher:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        timeout: float = 15.0,
        max_bytes: int = 2_000_000,
        resolver: Resolver = system_resolver,
    ) -> None:
        self.http, self.timeout, self.max_bytes, self.resolver = http, timeout, max_bytes, resolver

    async def fetch(self, url: str) -> FetchedPage:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            await assert_public_url(current, self.resolver)
            async with self.http.stream(
                "GET",
                current,
                follow_redirects=False,
                timeout=self.timeout,
                headers={"User-Agent": "deep-research-bot/0.1 (+https://example.org/bot)"},
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise FetchError(f"redirect without location from {current}")
                    current = urljoin(current, location)
                    continue
                if response.status_code >= 400:
                    raise FetchError(f"HTTP {response.status_code} from {current}")
                content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if content_type and not content_type.startswith(TEXT_TYPES):
                    raise FetchError(f"unsupported content type {content_type!r}")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) >= self.max_bytes:
                        break  # keep the first max_bytes; long pages are truncated, not rejected
                raw = bytes(body[: self.max_bytes]).decode(response.encoding or "utf-8", errors="replace")
            if content_type.startswith(("text/plain", "text/markdown")):
                text, title = raw, None
            else:
                text, title = await asyncio.to_thread(_extract, raw)
            text = text.strip()
            if not text:
                raise FetchError(f"no readable text at {current}")
            return FetchedPage(url, current, title, text, hashlib.sha256(text.encode()).hexdigest())
        raise FetchError(f"more than {MAX_REDIRECTS} redirects from {url}")


class FakeFetcher:
    async def fetch(self, url: str) -> FetchedPage:
        text = fake_web.page_text(url)
        if text is None:
            raise FetchError(f"the offline fetcher only serves fake example.org pages, not {url}")
        return FetchedPage(url, url, None, text, hashlib.sha256(text.encode()).hexdigest())
