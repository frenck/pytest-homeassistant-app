"""Check if everything that a page needs can be loaded."""

from __future__ import annotations

import re
from copy import copy
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import urldefrag, urljoin, urlsplit

import aiohttp
import pytest

if TYPE_CHECKING:
    from .http import Client, Response

# What a page can load, by where its address is
SOURCES = {"audio", "embed", "iframe", "img", "script", "source", "video"}
LINKS = {"icon", "manifest", "modulepreload", "preload", "stylesheet"}
# For how many seconds a page can load
TIMEOUT = 30
# Not the images, as many of those are never used. A browser knows better.
IN_STYLES = re.compile(
    r"""@import\s+(?:url\(\s*)?(?P<quote>["']?)(?P<url>[^"')\s;]+)(?P=quote)"""
)


@dataclass
class _Page(HTMLParser):
    """The addresses that are in a page."""

    base: str | None = None
    urls: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Prepare for reading."""
        super().__init__()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Remember what this loads."""
        values = {name: value for name, value in attrs if value}
        url = None
        if tag == "base":
            self.base = self.base or values.get("href")
        elif tag in SOURCES:
            url = values.get("src")
        elif tag == "link" and LINKS & set(values.get("rel", "").lower().split()):
            url = values.get("href")
        if url:
            self.urls.append(url)


class _BrokenFileError(Exception):
    """A file that a page needs is not what it should be."""


def _is_of_another(client: Client, url: str) -> bool:
    """Tell if this is on the same host as the app, but not a part of the app."""
    is_same_host = urlsplit(url)[:2] == urlsplit(client.url)[:2]
    return is_same_host and not url.startswith(f"{client.root}/")


async def _check_file(
    client: Client, url: str, auth: tuple[str, str] | None
) -> list[str]:
    """Check a file that a page needs, and return the addresses that are in there."""
    if _is_of_another(client, url):
        msg = f"{url} is not a part of the app"
        raise _BrokenFileError(msg)
    async with client.stream("GET", url, auth=auth, timeout=TIMEOUT) as response:
        if _is_of_another(client, str(response.url)):
            msg = f"{url} goes to {response.url}, which is not a part of the app"
            raise _BrokenFileError(msg)
        kind = response.headers.get("Content-Type", "")
        if not response.ok:
            msg = f"{url} gave {response.status}"
            raise _BrokenFileError(msg)
        if url.partition("?")[0].endswith((".css", ".js", ".mjs")) and (
            kind.startswith("text/html")
        ):
            # Apps with one page give that for everything they don't know
            msg = f"{url} is a page, not a file"
            raise _BrokenFileError(msg)
        # Anything else doesn't have to be read, and the video of a camera never ends
        if not kind.startswith("text/css"):
            return []
        text = await response.text(errors="replace")
        return [
            urljoin(str(response.url), match["url"])
            for match in IN_STYLES.finditer(text)
        ]


async def check_page(
    client: Client, path: str | None = None, *, auth: tuple[str, str] | None = None
) -> Response:
    """Check that a page opens, with all scripts, styles and images that it links to.

    Without a path, that is the page that users get first. Images that are in a stylesheet
    are not a part of that. The login in `auth` is sent as basic authentication.

    With Ingress, everything has to come from below the address of the app, as anything
    else ends up at Home Assistant itself. Other sites are not checked.
    """
    # The app can need what it puts in a cookie with the page, for the files of that page
    if client.cookies is None:
        client = client.new_session()
    page = await client.get(client.start if path is None else path, auth=auth)
    if not page.ok:
        pytest.fail(page.describe(), pytrace=False)
    if _is_of_another(client, page.url):
        pytest.fail(
            f"The page goes to {page.url}, which is not a part of the app",
            pytrace=False,
        )
    reader = _Page()
    reader.feed(page.text)
    base = urljoin(page.url, reader.base or "")

    todo = [urljoin(base, url) for url in reader.urls]
    sites = {urlsplit(client.url)[:2]: client}
    parts = urlsplit(page.url)
    if parts.hostname == urlsplit(client.url).hostname and parts[:2] not in sites:
        # The app can redirect to another one of its ports, while another host is not ours
        other = copy(client)
        other.url = other.root = f"{parts.scheme}://{parts.netloc}"
        sites[parts[:2]] = other
    seen: set[str] = set()
    problems = []
    while todo:
        url = urldefrag(todo.pop(0)).url
        site = sites.get(urlsplit(url)[:2])
        if url in seen or not site:
            continue
        seen.add(url)
        try:
            todo += await _check_file(site, url, auth)
        except (aiohttp.ClientError, TimeoutError) as err:
            problems.append(f"{url} does not load: {type(err).__name__}")
        except _BrokenFileError as err:
            problems.append(str(err))
    if problems:
        pytest.fail(
            f"Not everything on {page.url} works:\n" + "\n".join(problems),
            pytrace=False,
        )
    return page
