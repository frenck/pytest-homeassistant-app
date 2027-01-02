"""Send requests to an app, and describe what it answers."""

from __future__ import annotations

import asyncio
import json
import ssl
from contextlib import asynccontextmanager
from copy import copy
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit

import aiohttp
from yarl import URL

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from multidict import CIMultiDictProxy

TIMEOUT = 30
# How many server errors to keep for the report, as a test can get a lot of them
MAX_ERRORS = 5

# How much of an answer fits in a message about it
SHOWN_CHARACTERS = 500
# What is in a page, but not to be read by people
INVISIBLE = {"noscript", "script", "style", "template", "title"}


def leave_out_default_port(url: str) -> str:
    """Return an address like a response has it, so these can be compared."""
    parts = urlsplit(url)
    default = {"http": ":80", "https": ":443"}.get(parts.scheme, "")
    return parts._replace(netloc=parts.netloc.removesuffix(default)).geturl()


class _Reader(HTMLParser):
    """Finds the text that people see on a page."""

    def __init__(self) -> None:
        """Start outside of everything."""
        super().__init__()
        self.words: list[str] = []
        self._hidden_by: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002
        """Skip what follows, if nobody sees that."""
        if not self._hidden_by and tag in INVISIBLE:
            self._hidden_by = tag

    def handle_endtag(self, tag: str) -> None:
        """Continue after something that nobody sees."""
        if tag == self._hidden_by:
            self._hidden_by = None

    def handle_data(self, data: str) -> None:
        """Remember the text."""
        if not self._hidden_by:
            self.words += data.split()


@dataclass(frozen=True, repr=False)
class Response:
    """A response of an app, that has been read completely."""

    status: int
    url: str
    headers: CIMultiDictProxy[str]
    body: bytes

    @property
    def ok(self) -> bool:
        """Whether it worked."""
        return self.status < 400

    @property
    def text(self) -> str:
        """The body as text."""
        return self.body.decode(errors="replace")

    @property
    def visible_text(self) -> str:
        """The text that people see, if it's a page. Otherwise it's all of it."""
        if "html" not in self.headers.get("Content-Type", ""):
            return self.text.strip()
        reader = _Reader()
        reader.feed(self.text)
        # A page that is made by scripts has nothing to see without these
        return " ".join(reader.words) or self.text.strip()

    def json(self) -> Any:
        """Return the body as JSON."""
        return json.loads(self.body)

    def describe(self) -> str:
        """Return what was answered in short, for a message about a failure."""
        text = self.visible_text
        if len(text) > SHOWN_CHARACTERS:
            text = f"{text[:SHOWN_CHARACTERS]}... ({len(self.body)} bytes in total)"
        return f"{self.url} gave {self.status}: {text or 'nothing'}"

    def __repr__(self) -> str:
        """Return it in short, as pytest shows this if an assert fails."""
        return f"<Response {self.status} of {self.url}, {len(self.body)} bytes>"


async def read_response(answer: aiohttp.ClientResponse) -> Response:
    """Read everything that is left of a response."""
    return Response(
        status=answer.status,
        url=str(answer.url),
        headers=answer.headers,
        body=await answer.read(),
    )


class Client:
    """Send requests to an app. All paths are relative to the app.

    Each request is that of a new visitor, without the cookies of the one before it. Use
    `new_session()` for a visitor that keeps these, like after a login.
    """

    url: str

    def __init__(  # noqa: PLR0913
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        certificate: Path | None = None,
        verify: bool = True,
        browser_url: str | None = None,
        is_ingress: bool = False,
        start: str = "/",
    ) -> None:
        """Remember where the app is, and how to talk to it."""
        self.url = url = leave_out_default_port(url)
        # The page that users get first
        self.start = start
        # Everything of the app has to be below this. With Ingress, anything else on the
        # same host is of Home Assistant.
        parts = urlsplit(url)
        self.root = url if is_ingress else f"{parts.scheme}://{parts.netloc}"
        self.headers = headers or {}
        self.browser_url = browser_url
        # The last server error of each address, for the report of a test that fails
        self.errors: dict[str, Response] = {}
        # Those of one visitor, or nothing if each request is that of another one
        self.cookies: aiohttp.CookieJar | None = None
        self._ssl: ssl.SSLContext | bool = verify
        if certificate:
            self._ssl = ssl.create_default_context(cafile=str(certificate))

    def new_session(self, cookies: dict[str, str] | None = None) -> Self:
        """Return a client for one visitor, who keeps the cookies that the app gives.

        So after a login with this client, its other requests are logged in as well. It
        can start with cookies, like those of a browser.
        """
        client = copy(self)
        client.cookies = aiohttp.CookieJar(unsafe=True)
        client.cookies.update_cookies(cookies or {}, URL(self.url))
        return client

    def follow(self, url: str) -> Self | None:
        """Return the client for where a page of this one is, after any redirects.

        The app can send people to another one of its ports, which starts at that page then.
        On another host, it's not the app anymore.
        """
        url = leave_out_default_port(url)
        here, there = urlsplit(self.url), urlsplit(url)
        if there.hostname != here.hostname:
            return None
        if there[:2] == here[:2]:
            return self
        client = copy(self)
        client.root = client.url = f"{there.scheme}://{there.netloc}"
        client.start = url.removeprefix(client.root)
        # These can have a login, which is not for that port
        client.headers = {}
        return client

    def _open_session(self) -> aiohttp.ClientSession:
        """Return what sends the requests, with the cookies of this visitor."""
        cookies = self.cookies
        # An empty one is false, but it's still that of this visitor
        if cookies is None:
            cookies = aiohttp.CookieJar(unsafe=True)
        return aiohttp.ClientSession(cookie_jar=cookies)

    def _find_url(self, path: str) -> str:
        """Return the complete address of something in the app."""
        url = leave_out_default_port(path)
        return url if url.startswith(f"{self.root}/") else f"{self.url}{path}"

    def _arguments(
        self, headers: dict[str, str] | None, auth: tuple[str, str] | None
    ) -> dict[str, Any]:
        """Return the arguments that all requests have."""
        combined = {**self.headers, **(headers or {})}
        if auth:
            combined["Authorization"] = aiohttp.encode_basic_auth(*auth)
        return {"headers": combined, "ssl": self._ssl}

    @asynccontextmanager
    async def stream(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        auth: tuple[str, str] | None = None,
        timeout: float = TIMEOUT,
        **kwargs: Any,
    ) -> AsyncGenerator[aiohttp.ClientResponse]:
        """Send a request, to read the response yourself.

        This is for something that never ends, like a stream of events. The arguments
        are those of `request`.
        """
        async with (
            self._open_session() as session,
            session.request(
                method,
                self._find_url(path),
                timeout=aiohttp.ClientTimeout(total=timeout),
                **self._arguments(headers, auth),
                **kwargs,
            ) as response,
        ):
            yield response

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        auth: tuple[str, str] | None = None,
        timeout: float = TIMEOUT,
        **kwargs: Any,
    ) -> Response:
        """Send a request, and read the response.

        The path can also be a complete URL, like one that the app has on a page. The
        login in `auth` is sent as basic authentication, and not to a login form.

        Any other argument goes to aiohttp, like `json`, `data`, `params`, and
        `allow_redirects`.
        """
        async with self.stream(
            method, path, headers=headers, auth=auth, timeout=timeout, **kwargs
        ) as answer:
            response = await read_response(answer)
        if response.status >= 500:
            # The most recent one comes last
            self.errors.pop(response.url, None)
            self.errors[response.url] = response
            if len(self.errors) > MAX_ERRORS:
                del self.errors[next(iter(self.errors))]
        return response

    async def get(self, path: str, **kwargs: Any) -> Response:
        """Get something."""
        return await self.request("GET", path, **kwargs)

    async def post(self, path: str, **kwargs: Any) -> Response:
        """Send something."""
        return await self.request("POST", path, **kwargs)

    async def put(self, path: str, **kwargs: Any) -> Response:
        """Replace something."""
        return await self.request("PUT", path, **kwargs)

    async def patch(self, path: str, **kwargs: Any) -> Response:
        """Change something."""
        return await self.request("PATCH", path, **kwargs)

    async def delete(self, path: str, **kwargs: Any) -> Response:
        """Remove something."""
        return await self.request("DELETE", path, **kwargs)

    @asynccontextmanager
    async def websocket(
        self,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        auth: tuple[str, str] | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[aiohttp.ClientWebSocketResponse]:
        """Open a WebSocket."""
        async with self._open_session() as session:
            async with asyncio.timeout(TIMEOUT):
                websocket = await session.ws_connect(
                    self._find_url(path), **self._arguments(headers, auth), **kwargs
                )
            async with websocket:
                yield websocket
