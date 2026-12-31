"""What the simulated and the real Supervisor have in common."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiodocker
import pytest

from .config import complete_ports
from .docker import read_folder
from .helpers import wait_until
from .options import merge_options

if TYPE_CHECKING:
    from collections.abc import Callable

    from aiohasupervisor import SupervisorClient

    from .app import App
    from .config import AppConfig
    from .homeassistant import HomeAssistant


# The content itself, or a file or folder on the disk to get it from
type FileContent = str | bytes | Path


@dataclass(frozen=True)
class AppSetup:
    """Everything that is needed to start an app: which one, and with what."""

    config: AppConfig
    # Without an image, the Supervisor builds the app from its folder
    image: str
    # What the app becomes with `after_update()`, if that is another version
    new_config: AppConfig | None = None
    new_image: str = ""
    # What the user changed, with this version of the app and with an older one
    options: dict[str, Any] = field(default_factory=dict)
    old_options: dict[str, Any] = field(default_factory=dict)
    ports: dict[str, int | None] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    files: dict[str, FileContent] = field(default_factory=dict)
    # How many seconds the app gets to become ready
    ready_timeout: float = 120

    def check(self) -> None:
        """Fail the test if it asks for something that this app doesn't have."""
        schema = self.config.cleaned.get("schema")
        # With `schema: false`, an app accepts everything
        if isinstance(schema, dict) and (
            unknown := [name for name in self.options if name not in schema]
        ):
            pytest.fail(
                f"The app does not have these options: {', '.join(unknown)}. If an"
                " older version had them, use old_options.",
                pytrace=False,
            )

        folders = {*self.config.folders, *(self.new_config or self.config).folders}
        for path in self.files:
            if not any(f"{path}/".startswith(f"{folder}/") for folder in folders):
                pytest.fail(
                    f"The app has no folder for {path}, as that is not in the `map` of"
                    f" its config.yaml. It has: {', '.join(sorted(folders))}",
                    pytrace=False,
                )

    @property
    def saved_options(self) -> dict[str, Any]:
        """The options that a user has saved, with this version and an older one."""
        return merge_options(self.old_options, self.options)

    @property
    def all_options(self) -> dict[str, Any]:
        """The options that a user has saved, with the default of the others."""
        return merge_options(self.config.options, self.saved_options)

    @property
    def network(self) -> dict[str, int | None]:
        """All ports, like `80/tcp`, and the number that each is published as."""
        return self.config.ports | complete_ports(self.ports)

    def after_update(self) -> AppSetup:
        """Return the setup of the new version, with all that the user has saved."""
        return replace(
            self,
            config=self.new_config or self.config,
            image=self.new_image,
            # As soon as the user changes one port, the Supervisor saves all of them
            ports=self.network if self.ports else {},
        )

    def read_files(self) -> dict[str, bytes]:
        """Return the content of all files, by the path they get in the app."""
        files: dict[str, bytes] = {}
        for path, data in self.files.items():
            if isinstance(data, Path) and data.is_dir():
                inside = read_folder(data)
                files |= {f"{path.rstrip('/')}/{name}": inside[name] for name in inside}
            elif isinstance(data, Path):
                files[path] = data.read_bytes()
            else:
                files[path] = data.encode() if isinstance(data, str) else data
        return files


@dataclass(frozen=True)
class Request:
    """Something the app asked the Supervisor."""

    method: str
    path: str
    body: str

    def json(self) -> Any:
        """Return the body as JSON."""
        return json.loads(self.body)


@dataclass(frozen=True)
class Service:
    """A service that apps can use, like an MQTT broker."""

    # What apps get to connect with
    host: str
    port: int
    username: str
    password: str
    # Where the test can find it
    address: tuple[str, int]


@dataclass(frozen=True)
class SharedApp:
    """An app that tests share, with what tells if another test can use it too."""

    app: App
    setup: AppSetup
    # The `app_defaults` fixture that it was started with, as a class or file can have
    # its own
    defaults: object


class Supervisor(ABC):
    """The Supervisor that runs the app, which is simulated or real."""

    # The Home Assistant that comes with it, if any
    homeassistant: HomeAssistant | None = None

    # The host name or address of the published ports of apps, for the tests
    host: str

    # The Docker network that a browser has to be on, to reach the apps
    network_name = "bridge"

    # The app of the `shared_app` fixture, until a test needs one of its own
    shared: SharedApp | None = None

    def __init__(self) -> None:
        """Connect to Docker."""
        self.docker = aiodocker.Docker()
        # The authority behind the certificates in `/ssl`, that clients have to trust
        self.certificate = Path()
        # The services that run for the app, like `mqtt`
        self._services: dict[str, Service] = {}
        # Tells the user what takes so long
        self.tell: Callable[[str], None] = lambda _: None
        # Whether the users of the test are an admin
        self._is_admin: dict[str, bool] = {}

    @abstractmethod
    async def start(self) -> None:
        """Start it."""

    @abstractmethod
    async def close(self) -> None:
        """Stop it, and clean up everything."""

    @abstractmethod
    async def reset(self) -> None:
        """Forget everything of the previous test.

        An app that is shared stays, with the services that it uses.
        """

    @abstractmethod
    async def start_app(self, setup: AppSetup) -> App:
        """Start an app."""

    @abstractmethod
    async def remove_app(self, app: App) -> None:
        """Remove an app."""

    async def remove_shared_app(self) -> None:
        """Remove the app that tests share, for a test that needs its own."""
        if self.shared:
            app, self.shared = self.shared.app, None
            await self.remove_app(app)

    def check_user(self, username: str, *, admin: bool) -> None:
        """Fail if this user is someone with other rights already.

        The Supervisor remembers what a user can do, so that can't change in a test.
        """
        if self._is_admin.setdefault(username, admin) != admin:
            pytest.fail(
                f"There is a user {username} already, who is"
                f" {'not an' if admin else 'an'} admin. Use another name."
            )

    @abstractmethod
    async def add_user(self, username: str, password: str) -> None:
        """Add a user, who can log in to Home Assistant and its apps."""

    @abstractmethod
    async def add_service(self, name: str, **data: Any) -> None:
        """Add a service that apps can use, like `mqtt` or `mysql`."""

    @abstractmethod
    async def add_secret(self, name: str, value: Any) -> None:
        """Add a secret to Home Assistant, for an option like `!secret my_password`.

        A real Supervisor only looks for new ones each minute, so starting the app after
        this can take that long.
        """

    @property
    def api(self) -> SupervisorClient:
        """The API of the Supervisor, used as Home Assistant."""
        pytest.skip("The API needs a real Supervisor, use --supervisor for that")

    async def logs(self) -> dict[str, str]:
        """Return the logs for this test, besides that of the app, by their title."""
        return {}

    async def start_service(self, name: str) -> Service:
        """Start a real MQTT broker (`mqtt`) or MariaDB database (`mysql`) for apps.

        It's there until the end of the test, or as long as the app that is shared. If it
        already runs, you get that one.
        """
        if name not in self._services:
            self.tell(f"Starting the {name} service")
            self._services[name] = await self._start_service(name)
        return self._services[name]

    @abstractmethod
    async def _start_service(self, name: str) -> Service:
        """Start a service."""

    async def respond(self, path: str, data: Any) -> None:  # noqa: ARG002
        """Give another answer to a request of the app. The real one can't."""
        pytest.skip("Answers can only be changed without a real Supervisor")

    async def requests(self) -> list[Request]:
        """Return everything the app asked. The real one doesn't tell."""
        pytest.skip("Requests can only be seen without a real Supervisor")

    async def wait_for_request(
        self,
        method: str,
        path: str,
        *,
        timeout: float = 60,
    ) -> Request:
        """Wait until the app asks something, and return its last request for it."""

        async def asked() -> list[Request]:
            return [
                request
                for request in await self.requests()
                if (request.method, request.path) == (method, path)
            ]

        what = f"The app did not ask for {method} {path}"
        return (await wait_until(asked, what, timeout=timeout))[-1]
