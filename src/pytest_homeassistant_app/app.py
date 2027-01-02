"""A running app, and what tests can do with it.

`App` is the same for both Supervisors. What they do in their own way is in an
`AppControl`.
"""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from dataclasses import replace
from typing import TYPE_CHECKING, Any, NoReturn

import aiodocker
import aiohttp
import pytest

from .access import (
    Access,
    find_ipv4_only_ports,
    find_listening_ports,
    read_access,
)
from .config import RUNS_ONCE
from .docker import run_command, run_command_raw
from .helpers import wait_until
from .http import Client, Response
from .options import merge_options
from .readiness import (
    KEEP_RUNNING_SECONDS,
    SETTLE_SECONDS,
    SETTLE_SECONDS_IF_NOTHING_WORKS,
    Problem,
    Readiness,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from aiodocker.containers import DockerContainer

    from .config import AppConfig
    from .supervisor import AppSetup

# What a web server answers as long as there is nothing behind it
NOT_THERE_YET = (502, 503, 504)
# For how many seconds Docker waits for a health check that doesn't say how long it takes
HEALTH_CHECK_TIMEOUT = 30


class AppControl(ABC):
    """What an app needs its Supervisor for."""

    # What the app sees as the host. A simulated Supervisor shares nothing of that.
    host_container: DockerContainer | None = None

    def __init__(self, setup: AppSetup) -> None:
        """Remember how the app was set up."""
        self.setup = setup
        # All ports, like `80/tcp`, and the number that each is published as. The app can
        # change these itself, which it gets when it starts again.
        self.network = setup.network

    def find_port_inside(self, name: str) -> int:
        """Return the number that the app has to listen on for a port like `80/tcp`.

        That is 80, except on the network of the host. There it's what the user chose.
        """
        port = self.network.get(name)
        if self.setup.config.host_network and port:
            return port
        return int(name.partition("/")[0])

    def find_browser_address(self, name: str) -> str | None:  # noqa: ARG002
        """Return the host and port for a browser, if these are not the same for that.

        The browser runs in a container, so it can be on another network than the tests.
        """
        return None

    @abstractmethod
    async def find_ingress(self) -> Client | None:
        """Return a client for the app in Home Assistant, if that is possible."""

    @abstractmethod
    async def find_ingress_as(self, username: str, *, admin: bool) -> Client | None:
        """Return a client for the same, logged in as another user."""

    @abstractmethod
    async def find_ports(self) -> dict[str, int]:
        """Return the number that each port is published as, by names like `80/tcp`."""

    @abstractmethod
    async def read_options(self) -> dict[str, Any]:
        """Return the options that the Supervisor has now."""

    @abstractmethod
    async def change_options(self, options: dict[str, Any]) -> None:
        """Save options, which the app gets when it starts again."""

    @abstractmethod
    async def write_stdin(self, text: str) -> None:
        """Send something to the standard input of the app."""

    @abstractmethod
    def act_as_supervisor(self) -> AbstractAsyncContextManager[DockerContainer]:
        """Provide a container with Python, at the address of the Supervisor."""

    @abstractmethod
    def act_as_other(self) -> AbstractAsyncContextManager[DockerContainer]:
        """Provide a container with Python, that is nobody the app should trust."""

    @abstractmethod
    async def find_address(self) -> str:
        """Return where the app is, for these containers."""

    async def find_ingress_port(self) -> int | None:
        """Return the port for Ingress, which the Supervisor can have chosen."""
        return self.setup.config.ingress_port

    @abstractmethod
    async def restart(self) -> DockerContainer:
        """Restart the app, and return the container it has then."""

    @abstractmethod
    async def update(self) -> DockerContainer:
        """Update the app, and return the container it has then."""

    async def restore_backup(self) -> DockerContainer:
        """Back up the app, restore that, and return the container it has then."""
        pytest.skip("Backups need a real Supervisor, use --supervisor for that")


class App:
    """A running app, to use from the outside like Home Assistant and its users do."""

    # What is in its `config.yaml`
    config: AppConfig
    # The options that it was started with. Call `refresh` to find these.
    options: dict[str, Any]

    def __init__(  # noqa: PLR0913
        self,
        *,
        container: DockerContainer,
        config: AppConfig,
        host: str,
        control: AppControl,
        certificate: Path,
        ready_timeout: float = 120,
    ) -> None:
        """Use a container that has been started."""
        self.config = config
        self.control = control
        # What it logged each time before the last start, for the report of a failed test
        self.earlier_logs: list[str] = []
        # The last server error of each address, for the same
        self.errors: dict[str, Response] = {}
        self._ready_timeout = ready_timeout
        self._certificate = certificate
        self._container = container
        self._host = host
        self.options = {}
        self._ingress: Client | None = None
        self._ports: dict[str, int] = {}

    async def refresh(self) -> None:
        """Find out which options the app has, and where Ingress and its ports are.

        These can change when it starts again, or with another version of the app.
        """
        self.options = await self.control.read_options()
        ingress = await self.control.find_ingress()
        self._ingress = self._follow(ingress) if ingress else None
        self._ports = await self.control.find_ports()

    def _follow(self, client: Client) -> Client:
        """Remember the errors that this client gets."""
        client.errors = self.errors
        return client

    @property
    def ingress(self) -> Client:
        """The app like users see it in Home Assistant, logged in as the owner."""
        return self._require_ingress(self._ingress)

    async def ingress_as(self, username: str, *, admin: bool = False) -> Client:
        """Return the app in Home Assistant for another user, who is added if needed.

        The app gets the name of the user in the headers of each request.
        """
        client = await self.control.find_ingress_as(username, admin=admin)
        return self._follow(self._require_ingress(client))

    def _require_ingress(self, client: Client | None) -> Client:
        """Return the client, or end the test if there is none."""
        if not self.config.ingress:
            pytest.fail("This app does not have Ingress")
        if not client:
            pytest.skip(
                "Ingress needs the network of Home Assistant, which is in use on this"
                " machine. Use --supervisor to test in a real Home Assistant."
            )
        return client

    def port(
        self, port: int | str, *, ssl: bool | None = None, verify: bool = True
    ) -> Client:
        """Return the app on one of its published ports.

        It uses SSL if the app has an option for that, and it's on. Don't verify the
        certificate of an app that makes one itself.
        """
        name, number = self._find_port(port)
        if ssl is None:
            ssl = self.options.get("ssl") is True
        scheme = "https" if ssl else "http"
        for_browser = self.control.find_browser_address(name)
        return self._follow(
            Client(
                f"{scheme}://{self._host}:{number}",
                browser_url=f"{scheme}://{for_browser}" if for_browser else None,
                certificate=self._certificate if ssl and verify else None,
                verify=verify,
            )
        )

    def address(self, port: int | str) -> tuple[str, int]:
        """Return the host and number of a published port, for other protocols.

        A port is TCP by default, use something like `53/udp` for others.
        """
        return self._host, self._find_port(port)[1]

    def _find_port(self, port: int | str) -> tuple[str, int]:
        """Return the name of a port, and the number it is published as."""
        name = str(port) if "/" in str(port) else f"{port}/tcp"
        if name not in self._ports:
            enabled = ", ".join(self._ports) or "none"
            pytest.fail(f"Port {name} is not published, these are: {enabled}")
        return name, self._ports[name]

    @property
    def webui(self) -> Client:
        """The app like users see it with the button to open its web interface.

        The page that this opens is the `start` of the client.
        """
        webui = self.config.webui
        if not webui:
            pytest.fail("This app does not have a web interface of its own")
        number = webui.port.partition("/")[0]
        if number in self.config.cleaned.get("ports", {}):
            # Home Assistant opens the port of the app then, instead of the published one
            pytest.fail(
                f"The `webui` only works if the port is called `{number}/tcp` in the"
                " config.yaml"
            )
        ssl = webui.ssl
        if webui.ssl_option:
            ssl = self.options.get(webui.ssl_option) is True
        # An app that always uses SSL has its own certificate, not that of the user
        client = self.port(webui.port, ssl=ssl, verify=bool(webui.ssl_option))
        client.start = webui.path
        return client

    async def logs(self) -> str:
        """Return everything the app logged since it started the last time."""
        return "".join(await self._container.log(stdout=True, stderr=True))

    async def _state(self) -> dict[str, Any]:
        """Return the state of the container."""
        state: dict[str, Any] = (await self._container.show())["State"]
        return state

    async def is_running(self) -> bool:
        """Tell if the app is running."""
        return bool((await self._state())["Running"])

    async def exit_code(self) -> int:
        """Return the exit code of the app, once it has stopped."""
        return int((await self._state())["ExitCode"])

    async def run(self, *command: str) -> str:
        """Run a command inside the app that has to work, and return its output."""
        exit_code, output = await run_command(self._container, list(command))
        if exit_code:
            pytest.fail(f"{' '.join(command)} gave {exit_code}:\n{output}")
        return output

    async def read_file(self, path: str) -> str:
        """Return the content of a text file inside the app."""
        content = await self.read_bytes(path)
        try:
            return content.decode()
        except UnicodeDecodeError:
            pytest.fail(f"{path} is not a text file, use read_bytes() for that")

    async def read_bytes(self, path: str) -> bytes:
        """Return the content of any file inside the app, like a database."""
        exit_code, output = await run_command_raw(self._container, ["cat", path])
        if exit_code:
            pytest.fail(f"Can't read {path}: {output.decode(errors='replace')}")
        return output

    async def stop(self) -> int:
        """Ask the app to stop, like the Supervisor does, and return its exit code."""
        await self._container.stop(t=self.config.stop_timeout)
        return await self.exit_code()

    async def restart(self) -> None:
        """Restart the app like a user does, and wait until it's ready again.

        It keeps its data, and gets the options that the Supervisor has by then. Anything
        else it wrote is gone, as it gets a new container. So its log is empty as well.
        """
        await self._replace(self.control.restart)

    async def update(self) -> None:
        """Update the app like a user does, and wait until it's ready again.

        It gets the version that is being tested, with the data and options that it
        has. So start the app with an older `image` first.
        """
        await self._replace(self.control.update)

    async def restore_backup(self) -> None:
        """Back up the app, restore that backup, and wait until it's ready again."""
        await self._replace(self.control.restore_backup)

    async def _replace(self, replace: Callable[[], Awaitable[DockerContainer]]) -> None:
        """Continue with another container, once the app in there is ready."""
        self.earlier_logs.append(await self.logs())
        self._container = await replace()
        self.config = self.control.setup.config
        await self.refresh()
        await self.wait_until_ready()

    async def set_options(self, options: dict[str, Any]) -> None:
        """Change options like a user does. The app gets these with `restart()`.

        The options that are not mentioned stay the same. The test fails if the
        Supervisor refuses them.
        """
        changed = merge_options(await self.current_options(), options)
        await self.control.change_options(changed)

    async def write_stdin(self, data: str | dict[str, Any]) -> None:
        """Send a line to the standard input of the app, like `hassio.app_stdin` does.

        That sends JSON, so the app gets a text with quotes around it.
        """
        if not self.config.cleaned.get("stdin"):
            pytest.fail("This app does not have `stdin` in its config.yaml")
        await self.control.write_stdin(json.dumps(data))

    async def access(self) -> Access:
        """Return what the app really has access to, as told by the kernel."""
        return await read_access(self._container, self.control.host_container)

    async def health(self) -> str | None:
        """Return what Docker says: `starting`, `healthy` or `unhealthy`.

        It's `None` for an app that doesn't have a health check.
        """
        status = (await self._state()).get("Health", {}).get("Status", "none")
        return None if status == "none" else status

    async def wait_for_health(self, health: str, timeout: float = 120) -> None:
        """Wait until Docker says that the app is `healthy`, or `unhealthy`."""
        if await self.health() is None:
            pytest.fail("This app does not have a health check")

        async def has_health() -> bool:
            return await self.health() == health

        what = f"The app did not become {health}"
        await wait_until(has_health, what, timeout=timeout)

    async def run_health_check(self) -> bool:
        """Run the health check of the app right now, and tell if it's happy.

        Docker only does that every now and then. The test fails if the app doesn't have
        a health check.
        """
        config = (await self._container.show())["Config"]
        if ((config.get("Healthcheck") or {}).get("Test") or ["NONE"])[0] == "NONE":
            pytest.fail("This app does not have a health check")
        return await self._ask_health(config) is None

    async def _ask_health(self, config: dict[str, Any]) -> str | None:
        """Run the health check, and return what it complains about, if it does."""
        check = config["Healthcheck"]
        kind, *command = check["Test"]
        if kind == "CMD-SHELL":
            # An image can have another one, with `SHELL`
            command = [*(config.get("Shell") or ["/bin/sh", "-c"]), *command]
        # Docker has this in nanoseconds, and does the same without it
        timeout = check.get("Timeout", 0) / 1e9 or HEALTH_CHECK_TIMEOUT
        try:
            async with asyncio.timeout(timeout):
                exit_code, output = await run_command(self._container, command)
        except TimeoutError:
            return f"nothing within {timeout:g} seconds"
        return output.strip() if exit_code else None

    async def current_options(self) -> dict[str, Any]:
        """Return the options the Supervisor has now, which the app can have changed."""
        return await self.control.read_options()

    async def wait_for_exit(self, timeout: float = 60) -> int:
        """Wait until the app stops by itself, and return its exit code."""

        async def stopped() -> bool:
            return not await self.is_running()

        await wait_until(stopped, "The app did not stop", timeout=timeout)
        return await self.exit_code()

    async def wait_for_log(
        self,
        text: str,
        *,
        times: int = 1,
        timeout: float = 60,
    ) -> None:
        """Wait until the app has logged something, one or more times.

        It only looks at the log since the app started the last time.
        """

        async def logged() -> bool:
            # In this order, to not miss the last things it logged
            running = await self.is_running()
            if (await self.logs()).count(text) >= times:
                return True
            if not running:
                await self._fail_stopped()
            return False

        await wait_until(logged, f"The app did not log {text!r}", timeout=timeout)

    async def wait_until_ready(self, timeout: float | None = None) -> None:
        """Wait until the app works, as far as can be told from the outside.

        That's when Ingress and its ports answer, and its health check is happy. An
        app without any of those has to keep running for a while, or to end well if it
        has `startup: once`. The default timeout is that of `--app-timeout`.

        An app that only gives the same server error fails after a quarter of that time.
        """
        timeout = self._ready_timeout if timeout is None else timeout
        readiness = Readiness(timeout)

        async def is_ready() -> bool:
            is_ready = readiness.update(await self._find_problems())
            if readiness.is_hopeless:
                pytest.fail(
                    f"{describe()}, as it keeps giving the same error", pytrace=False
                )
            # It can also have stopped because of what was just asked
            await self._check_running()
            return is_ready

        def describe() -> str:
            what = "The app did not get ready"
            return f"{readiness.problem.text}\n{what}" if readiness.problem else what

        await wait_until(is_ready, describe, timeout=timeout)

    async def _check_running(self) -> None:
        """Fail if the app has stopped, unless it's an app that is done by then."""
        state = await self._state()
        is_done = self.config.startup == RUNS_ONCE and state["ExitCode"] == 0
        if not state["Running"] and not is_done:
            await self._fail_stopped(
                " If it needs options or files to start, give it those with the"
                " `app_defaults` fixture."
            )

    async def _find_problems(self) -> list[Problem]:
        """Return why the app may not be ready right now."""
        await self._check_running()
        details = await self._container.show()
        state = details["State"]
        if not state["Running"]:
            return []
        if self.config.startup == RUNS_ONCE:
            # It can have a port or health check as well, but it's only done when it ends
            return [Problem("It did not end yet", "running")]
        health = (state.get("Health") or {"Status": "none"})["Status"]
        # Docker can wait for half a minute before it runs the check, so don't wait for that
        if health not in ("healthy", "none"):
            try:
                complaint = await self._ask_health(details["Config"])
            except aiodocker.DockerError as err:
                # The app stopped in the meantime, or it's still too early for it
                complaint = str(err)
            if complaint is not None:
                text = f"Its health check says: {complaint or 'nothing'}"
                return [Problem(text, "health check")]
        if self._ingress or self._ports:
            problems = await self._find_network_problems()
            if health == "healthy" and await self.health() != health:
                # This is why it's asked again, as a request can be too much for it
                text = "Its health check is not happy anymore"
                problems.append(Problem(text, "health check"))
            return problems
        if health != "none":
            return []
        text = "It has no port, Ingress or health check that tells if it works"
        return [Problem(text, "running", settles_after=KEEP_RUNNING_SECONDS)]

    async def _find_network_problems(self) -> list[Problem]:
        """Return why Ingress or the ports may not be ready right now."""
        unused = await self.find_unused_ports()
        checks = [
            *([self._find_ingress_problem(self._ingress)] if self._ingress else []),
            *(self._find_port_problem(name, unused.get(name)) for name in self._ports),
        ]
        found = [await check for check in checks]
        problems = [problem for problem in found if problem]
        if len(problems) < len(checks):
            return problems
        return [
            replace(
                problem,
                settles_after=max(
                    problem.settles_after, SETTLE_SECONDS_IF_NOTHING_WORKS
                ),
            )
            for problem in problems
        ]

    async def _find_ingress_problem(self, ingress: Client) -> Problem | None:
        """Return why the app can't be opened with Ingress yet, if that is the case."""
        try:
            # The first time can take long, as some apps set up their database by then
            response = await ingress.get(ingress.start, timeout=30)
        except (aiohttp.ClientError, TimeoutError) as err:
            return Problem(f"Ingress does not answer: {type(err).__name__}", "Ingress")
        if response.ok:
            return None
        text = f"Ingress does not work: {response.describe()}"
        about = f"Ingress {response.status}"
        if response.status >= 500:
            # The app itself has to answer before an error says something about it
            return Problem(text, about, is_final=response.status not in NOT_THERE_YET)
        # Some apps have no page here at all, others don't have it yet while they start
        return Problem(text, about, settles_after=SETTLE_SECONDS)

    async def _find_port_problem(self, name: str, unused: str | None) -> Problem | None:
        """Return why a port can't be used yet, if that is the case.

        Any program can use a port. But if it's a web server that has nothing behind it
        yet, there is more to wait for.
        """
        about = f"port {name}"
        if unused:
            return Problem(unused, about, settles_after=SETTLE_SECONDS)
        if name.endswith("/udp"):
            return None
        try:
            response = await self.port(name).get("/", timeout=5)
        except (aiohttp.ClientError, TimeoutError):
            return None
        if response.status in NOT_THERE_YET:
            return Problem(f"Port {name} gives {response.status}", about)
        return None

    async def find_unused_ports(self) -> dict[str, str]:
        """Return published ports that nobody can use, with the reason for each.

        Either nothing listens on it, or only for the app itself.
        """
        listening = {
            protocol: await find_listening_ports(self._container, protocol)
            for protocol in {name.partition("/")[2] for name in self._ports}
        }
        problems = {}
        for name in self._ports:
            number = self.control.find_port_inside(name)
            reachable = listening[name.partition("/")[2]].get(number)
            if reachable is None:
                problems[name] = f"The app does not listen on port {name}"
            elif not reachable:
                problems[name] = (
                    f"The app listens on port {name}, but only for itself (localhost)"
                )
        return problems

    async def find_ports_without_ipv6(self) -> dict[str, str]:
        """Return published TCP ports that can only be used with IPv4, with the reason.

        This is for an app on the network of the host. For any other app, Docker makes its
        ports available for both.
        """
        if not self.config.host_network:
            return {}
        numbers = await find_ipv4_only_ports(self._container)
        return {
            name: f"The app listens on port {name}, but not for IPv6"
            for name in self._ports
            if name.endswith("/tcp") and self.control.find_port_inside(name) in numbers
        }

    async def _fail_stopped(self, hint: str = "") -> NoReturn:
        """Fail because the app has stopped."""
        code = await self.exit_code()
        pytest.fail(f"The app stopped with exit code {code}.{hint}", pytrace=False)
