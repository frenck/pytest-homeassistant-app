"""Tests for checking if an app can be used without Ingress."""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from builders import make_config, make_response
from pytest_homeassistant_app import check_direct_access
from pytest_homeassistant_app import direct as module

SSL_ERROR = aiohttp.ClientConnectorSSLError(Mock(), OSError("No SSL"))
CERTIFICATE_ERROR = aiohttp.ClientConnectorCertificateError(
    Mock(), aiohttp.ClientError("Of someone else")
)
OTHER_PROTOCOL = aiohttp.ServerDisconnectedError()
WORKS = make_response()


@pytest.fixture(autouse=True)
def check_page(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Provide the check of a page, which has tests of its own."""
    instance = AsyncMock()
    monkeypatch.setattr(module, "check_page", instance)
    return instance


@pytest.fixture(autouse=True)
def check_login(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Provide the check of a login, which has tests of its own."""
    instance = AsyncMock()
    monkeypatch.setattr(module, "check_login", instance)
    return instance


async def _answer(
    first: Any, last: Any, _path: str, *, allow_redirects: bool = True, **_: Any
) -> Any:
    """Return or raise what a request gives."""
    answer = last if allow_redirects else first
    if isinstance(answer, Exception):
        raise answer
    return answer


def make_app(
    answers: dict[str, Any],
    *,
    ssl: bool | None = None,
    unused: dict[str, str] | None = None,
    only_ipv4: dict[str, str] | None = None,
    link: str = "",
    webui: Any = WORKS,
    **data: Any,
) -> Mock:
    """Return an app that gives these answers on its ports."""
    clients = {}
    for name, answer in answers.items():
        # The first is without following a redirect, and the last one stays
        first, *_, last = answer if isinstance(answer, list) else [answer, answer]
        get = AsyncMock(side_effect=partial(_answer, first, last))
        clients[name] = SimpleNamespace(get=get, start="/")
    if link:
        data["webui"] = link
    if ssl is not None:
        data["schema"] = {"ssl": "bool"}
    return Mock(
        clients=clients,
        config=make_config(**data),
        control=Mock(network={**dict.fromkeys(answers, 18000), "5/tcp": None}),
        find_ports_without_ipv6=AsyncMock(return_value=only_ipv4 or {}),
        find_unused_ports=AsyncMock(return_value=unused or {}),
        options={} if ssl is None else {"ssl": ssl},
        port=lambda name, **_: clients[name],
        webui=SimpleNamespace(
            get=AsyncMock(side_effect=partial(_answer, webui, webui)), start="/web"
        ),
    )


@pytest.mark.parametrize("ssl", [None, False, True])
async def test_checks_the_page_of_each_port(
    check_page: AsyncMock, *, ssl: bool | None
) -> None:
    """A page that opens can still miss something."""
    app = make_app({"80/tcp": make_response(), "53/udp": None}, ssl=ssl)
    await check_direct_access(Mock(), app)
    check_page.assert_awaited_once_with(app.clients["80/tcp"], auth=None)


async def test_uses_the_link_to_the_web_interface(check_page: AsyncMock) -> None:
    """That has its own path, and can always use HTTPS."""
    answers = {"80/tcp": make_response(), "81/tcp": make_response()}
    app = make_app(answers, link="https://[HOST]:[PORT:80]/web")
    await check_direct_access(Mock(), app)
    assert [call.args[0] for call in check_page.await_args_list] == [
        app.webui,
        app.clients["81/tcp"],
    ]
    app.clients["80/tcp"].get.assert_not_awaited()


async def test_needs_a_web_interface_that_answers() -> None:
    """Any other port can be for something else, but not this one."""
    app = make_app(
        {"80/tcp": None}, link="http://[HOST]:[PORT:80]/", webui=OTHER_PROTOCOL
    )
    with pytest.raises(
        pytest.fail.Exception, match="does not open: ServerDisconnected"
    ):
        await check_direct_access(Mock(), app)


@pytest.mark.parametrize(
    "answers",
    [
        # A redirect to the number that the port has in the app, or to itself
        [make_response(302), SSL_ERROR],
        [make_response(302), aiohttp.TooManyRedirects(Mock(), ())],
        [aiohttp.ClientPayloadError("Too short"), None],
    ],
)
async def test_finds_a_page_that_does_not_open(answers: list[Any]) -> None:
    """A web server that answers has to do that well."""
    with pytest.raises(
        pytest.fail.Exception, match="page on port 80/tcp does not open"
    ):
        await check_direct_access(Mock(), make_app({"80/tcp": answers}))


@pytest.mark.parametrize(
    ("kind", "auth_api", "checked"),
    [
        ('Basic realm="Home Assistant"', True, True),
        ('Basic realm="Something else"', False, False),
        ("Bearer", True, False),
        (None, True, False),
    ],
)
async def test_checks_the_login_of_home_assistant(
    check_login: AsyncMock,
    check_page: AsyncMock,
    *,
    kind: str | None,
    auth_api: bool,
    checked: bool,
) -> None:
    """An app can have a login of its own, which we don't know."""
    answer = Mock(
        status=401, ok=False, headers={"WWW-Authenticate": kind} if kind else {}
    )
    supervisor = Mock()
    page = make_response() if checked else answer
    app = make_app({"80/tcp": [answer, page]}, auth_api=auth_api)
    client = app.clients["80/tcp"]
    await check_direct_access(supervisor, app)
    if checked:
        username, password = module.LOGIN
        check_login.assert_awaited_once_with(
            supervisor, client, "/", username=username, password=password
        )
        check_page.assert_awaited_once_with(client, auth=module.LOGIN)
    else:
        check_login.assert_not_awaited()
        check_page.assert_not_awaited()


@pytest.mark.parametrize("status", [403, 404, 501])
async def test_accepts_a_port_without_a_page(
    check_page: AsyncMock, status: int
) -> None:
    """It can be an API, or a proxy for something else."""
    await check_direct_access(Mock(), make_app({"80/tcp": make_response(status)}))
    check_page.assert_not_awaited()


async def test_finds_a_server_error() -> None:
    """That is never on purpose."""
    with pytest.raises(pytest.fail.Exception, match="gave 500: Oops"):
        await check_direct_access(
            Mock(), make_app({"80/tcp": make_response(500, b"Oops")})
        )


@pytest.mark.parametrize("ssl", [None, False])
@pytest.mark.parametrize("error", [SSL_ERROR, OTHER_PROTOCOL, TimeoutError()])
async def test_accepts_other_protocols(error: Exception, *, ssl: bool | None) -> None:
    """Anything can use a port."""
    await check_direct_access(Mock(), make_app({"80/tcp": error}, ssl=ssl))


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (SSL_ERROR, "Port 80/tcp does not use SSL"),
        (TimeoutError(), "Port 80/tcp does not use SSL"),
        (CERTIFICATE_ERROR, "Port 80/tcp has another certificate"),
    ],
)
async def test_needs_a_port_with_ssl(error: Exception, message: str) -> None:
    """Someone who turns the option on, expects to be safe."""
    app = make_app(
        {"80/tcp": error, "81/tcp": None}, ssl=True, unused={"81/tcp": "Closed"}
    )
    with pytest.raises(
        pytest.fail.Exception, match="No port has the certificate"
    ) as err:
        await check_direct_access(Mock(), app)
    assert message in str(err.value)
    assert "Closed" in str(err.value)


@pytest.mark.parametrize("answer", [make_response(), OTHER_PROTOCOL])
async def test_accepts_another_port_without_ssl(answer: Any) -> None:
    """One port with SSL is enough, and that doesn't have to be a web server."""
    await check_direct_access(
        Mock(), make_app({"80/tcp": answer, "81/tcp": SSL_ERROR}, ssl=True)
    )


async def test_needs_a_port_that_is_used() -> None:
    """Without SSL to turn on, a port can depend on something that we don't know."""
    unused = {"80/tcp": "Closed"}
    await check_direct_access(Mock(), make_app({"80/tcp": None}, unused=unused))
    with pytest.raises(
        pytest.fail.Exception, match=r"Nobody can use the app.*\nClosed"
    ):
        await check_direct_access(
            Mock(), make_app({"80/tcp": None}, unused=unused, ssl=False)
        )


async def test_needs_ports() -> None:
    """A test that asks for it expects one."""
    with pytest.raises(pytest.fail.Exception, match="does not publish any TCP ports"):
        await check_direct_access(Mock(), make_app({"53/udp": None}))


async def test_needs_ipv6() -> None:
    """The address of Home Assistant can be one of these."""
    app = make_app({"80/tcp": make_response()}, only_ipv4={"80/tcp": "Only IPv4"})
    with pytest.raises(pytest.fail.Exception, match=r"Not everyone.*\nOnly IPv4"):
        await check_direct_access(Mock(), app)
