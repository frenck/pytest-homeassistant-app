"""Start an app for a test, with what the test asks for."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from .options import merge_options
from .supervisor import AppSetup, FileContent

if TYPE_CHECKING:
    from .app import App
    from .config import AppConfig
    from .report import UsedByTest
    from .supervisor import Supervisor


class AppDefaults(TypedDict, total=False):
    """What an app needs to start, for the `app_defaults` fixture."""

    options: dict[str, Any]
    ports: dict[str, int | None]
    env: dict[str, str]
    files: dict[str, FileContent]
    timeout: float


class StartApp:
    """Start an app. This is what the `start_app` fixture gives to a test."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        config: AppConfig,
        image: str,
        defaults: AppDefaults,
        folder: Path,
        ready_timeout: float,
        supervisor: Supervisor,
        used: UsedByTest,
    ) -> None:
        """Remember which app is tested, and what all tests give to it.

        The folder is that of the test, which the files of a test are relative to.
        """
        self._config = config
        self._image = image
        self._defaults = defaults
        self._folder = folder
        self._ready_timeout = ready_timeout
        self._supervisor = supervisor
        self._used = used
        self._lock = asyncio.Lock()

    async def __call__(  # noqa: PLR0913
        self,
        *,
        config: AppConfig | None = None,
        image: str | None = None,
        options: dict[str, Any] | None = None,
        old_options: dict[str, Any] | None = None,
        ports: dict[str, int | None] | None = None,
        env: dict[str, str] | None = None,
        files: dict[str, FileContent | None] | None = None,
        timeout: float | None = None,
    ) -> App:
        """Start the app, with changes to what is in `app_defaults`.

        There can only be one app at a time, so this removes the one before it.

        - `config` and `image` start another version of the app, for testing updates.
        - `options` are added to the default ones of the app.
        - `old_options` are what the user saved with an older version of the app, to
          test if it migrates them. These can be options that are gone now.
        - `ports` are published if they have a number, and not if it's `None`.
        - `files` are put in the folders of the app, by the path they have in there.
          They can be the content, or the `Path` of a file or folder next to the test.
          Use `None` to leave out one of `app_defaults`.
        - `env` adds environment variables. A real Supervisor can't do that.
        - `timeout` is how many seconds the app can take to get ready, instead of
          `--app-timeout`.
        """
        if config and not image:
            image = config.image
        setup = self.make_setup(
            config=config or self._config,
            image=image or self._image,
            options=options or {},
            old_options=old_options or {},
            ports=ports or {},
            env=env or {},
            files=files or {},
            timeout=timeout,
        )
        setup.check()
        # A test can start apps at the same time, and then the last one has to win
        async with self._lock:
            await self._supervisor.remove_shared_app()
            await self.remove()
            self._used.own_app = app = await self._supervisor.start_app(setup)
        return app

    async def remove(self) -> None:
        """Remove the app that this test has started, if there is one."""
        app, self._used.own_app = self._used.own_app, None
        if app:
            await self._supervisor.remove_app(app)

    def make_default_setup(self) -> AppSetup:
        """Return how the app starts if a test doesn't change anything."""
        return self.make_setup(
            config=self._config,
            image=self._image,
            options={},
            old_options={},
            ports={},
            env={},
            files={},
            timeout=None,
        )

    def make_setup(  # noqa: PLR0913
        self,
        *,
        config: AppConfig,
        image: str,
        options: dict[str, Any],
        old_options: dict[str, Any],
        ports: dict[str, int | None],
        env: dict[str, str],
        files: dict[str, FileContent | None],
        timeout: float | None,
    ) -> AppSetup:
        """Add what a test asks for to what all tests have."""
        defaults = self._defaults
        wanted = {**defaults.get("files", {}), **files}
        return AppSetup(
            config=config,
            image=image,
            new_config=self._config,
            new_image=self._image,
            options=merge_options(defaults.get("options", {}), options),
            old_options=old_options,
            ports={**defaults.get("ports", {}), **ports},
            env={**defaults.get("env", {}), **env},
            files={
                **self._find_certificate(config),
                **{
                    path: self._folder / content
                    if isinstance(content, Path)
                    else content
                    for path, content in wanted.items()
                    if content is not None
                },
            },
            ready_timeout=timeout or defaults.get("timeout") or self._ready_timeout,
        )

    def _find_certificate(self, config: AppConfig) -> dict[str, FileContent]:
        """Return the certificate that a user has, if the app has the folder for it."""
        if "/ssl" not in config.maps:
            return {}
        folder = self._supervisor.certificate.parent
        names = ("fullchain.pem", "privkey.pem")
        return {f"/ssl/{name}": folder / name for name in names}
