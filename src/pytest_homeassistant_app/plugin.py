"""The entry point for pytest: the options, hooks and fixtures.

All tests that use an app share one Supervisor, as starting that takes a while. That only
works if they also share its event loop, which is what most of the hooks are for.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import warnings
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from .browser import Browser, OpenPage
from .building import BASE, BuildError, build_app, describe_build
from .certificates import create_certificate
from .config import AppConfig, AppNotFoundError
from .helpers import run_all
from .real.versions import CHANNELS
from .report import USED_BY_TEST, UsedByTest
from .simulated import SimulatedSupervisor, check_config
from .start import AppDefaults, StartApp
from .store import find_in_store
from .supervisor import AppSetup, SharedApp, Supervisor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Generator, Iterator, Sequence

    from playwright.async_api import Page

    from .app import App
    from .homeassistant import HomeAssistant
    from .http import Client


# All fixtures that are used by tests with a Supervisor. These have to run in the event loop
# that such tests share.
SESSION_LOOP_FIXTURES = pytest.StashKey[set[pytest.FixtureDef[Any]]]()

# The first test for which the shared app did not start, and how it was started
SHARED_APP_FAILURE = pytest.StashKey[tuple[str, AppSetup]]()

# After how many seconds to tell that the app is still starting
TELL_AFTER = 10


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add the options to choose the app and the Supervisor."""
    group = parser.getgroup("homeassistant-app", "Home Assistant Apps")
    group.addoption(
        "--app",
        type=Path,
        help="folder of the app, or the folder above it (default: the current folder,"
        " or the root folder of the tests)",
    )
    group.addoption(
        "--app-image", help="image to test, instead of building it from the folder"
    )
    group.addoption(
        "--app-base",
        metavar="IMAGE",
        help="base image to build the app with, instead of the one in its Dockerfile",
    )
    group.addoption(
        "--app-store",
        metavar="STORE",
        help="Git repository or folder of the store where users get the app, to test"
        " updates from the version in there",
    )
    parser.addini("app_store", "default for --app-store")
    group.addoption(
        "--app-timeout",
        type=float,
        default=120,
        metavar="SECONDS",
        help="how long the app can take to get ready (default: 120)",
    )
    group.addoption(
        "--supervisor",
        metavar="VERSION",
        help="test in a real Home Assistant, with this version of the Supervisor, or"
        f" the one of a channel: {', '.join(CHANNELS)}",
    )
    group.addoption(
        "--homeassistant",
        metavar="VERSION",
        help="version or channel of that Home Assistant (default: the one that goes"
        " with the Supervisor)",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Prepare for tests that are async, without having to configure that."""
    config.addinivalue_line(
        "markers",
        "app(options, old_options, ports, env, files, timeout): how to start the app of"
        " the `app` fixture",
    )
    # The fixtures of this plugin all choose their own, so there is no need to
    warnings.filterwarnings("ignore", message=".*asyncio_default_fixture_loop_scope")
    # A real Home Assistant always comes with a real Supervisor
    if config.option.homeassistant and not config.option.supervisor:
        config.option.supervisor = "stable"
    if config.option.app_base and config.option.app_image:
        msg = "Use --app-base or --app-image, and not both"
        raise pytest.UsageError(msg)
    if config.option.asyncio_mode is None and not _has_asyncio_mode(config):
        config.option.asyncio_mode = "auto"


def _has_asyncio_mode(config: pytest.Config) -> bool:
    """Tell if the project has chosen a mode for its async tests itself.

    That is in its configuration, or with `-o asyncio_mode=strict`. `getini` can't tell the
    difference between that and the default.
    """
    if any(
        line.startswith("asyncio_mode=") for line in config.option.override_ini or ()
    ):
        return True
    if not config.inipath:
        return False
    text = config.inipath.read_text(encoding="utf-8")
    return bool(re.search(r"^\s*asyncio_mode\s*=", text, re.MULTILINE))


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Put tests that share an app together, and all tests in the same event loop."""
    _run_shared_app_first(items)
    fixtures = config.stash.setdefault(SESSION_LOOP_FIXTURES, set())
    for item in items:
        if _uses_supervisor(item):
            if inspect.iscoroutinefunction(getattr(item, "function", None)):
                item.add_marker(pytest.mark.asyncio(loop_scope="session"), append=False)
            for name in _fixture_names(item):
                fixtures.update(_find_used_fixtures(item, name))


def _run_shared_app_first(items: list[pytest.Item]) -> None:
    """Sort the tests in each file, so a shared app doesn't start more than once."""
    first_in_file: dict[Path, int] = {}
    for number, item in enumerate(items):
        first_in_file.setdefault(item.path, number)
    items.sort(
        key=lambda item: (
            first_in_file[item.path],
            "shared_app" not in _fixture_names(item),
        )
    )


def _fixture_names(item: pytest.Item) -> list[str]:
    """Return the names of all fixtures that a test uses, also by other fixtures."""
    return getattr(item, "fixturenames", [])


def _find_fixtures(item: pytest.Item, name: str) -> Sequence[pytest.FixtureDef[Any]]:
    """Return the fixtures that a test can use by a name, and the one it gets is last.

    There can be more, as a class or file can replace the one of a `conftest.py`.
    """
    manager = item.session._fixturemanager  # noqa: SLF001
    return manager.getfixturedefs(name, item) or ()


def _find_used_fixtures(
    item: pytest.Item, name: str
) -> Iterator[pytest.FixtureDef[Any]]:
    """Return the fixtures that a test really uses by a name.

    That is the one it gets, and those that it replaces if it asks for them.
    """
    for fixture in reversed(_find_fixtures(item, name)):
        yield fixture
        if name not in fixture.argnames:
            break


def _identify_defaults(
    item: pytest.Item,
) -> tuple[list[pytest.FixtureDef[Any]], dict[str, object]]:
    """Return what tells if `app_defaults` is the same for two tests.

    That is the fixture itself and all that it uses, with their parameters. A class can
    replace any of those.
    """
    names = ["app_defaults"]
    fixtures = []
    for name in names:
        for fixture in _find_used_fixtures(item, name):
            fixtures.append(fixture)
            names += [other for other in fixture.argnames if other not in names]
    callspec = getattr(item, "callspec", None)
    parameters = callspec.params if callspec else {}
    return (
        fixtures,
        {name: parameters[name] for name in names if name in parameters},
    )


def _uses_supervisor(item: pytest.Item) -> bool:
    """Tell if a test uses the Supervisor, also if that is by using an app."""
    return "_supervisor" in _fixture_names(item)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_fixture_setup(
    fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest
) -> Generator[None, Any, Any]:
    """Run the async fixtures of these tests in the same event loop as well.

    Without this, everyone would have to choose that for their own fixtures. There is no
    official way to do it for them, so this sets the attribute that pytest-asyncio uses to
    remember what was chosen. `test_knows_where_the_loop_of_a_fixture_is_kept` fails if
    that changes.
    """
    if isinstance(request.node, pytest.Item):
        shares_loop = _uses_supervisor(request.node)
    else:
        # This fixture is for more than one test, so look at all of them
        shares_loop = fixturedef in request.config.stash[SESSION_LOOP_FIXTURES]
    # A fixture in a class is a method, which can't have attributes itself
    function = getattr(fixturedef.func, "__func__", fixturedef.func)
    with pytest.MonkeyPatch.context() as patch:
        if shares_loop and getattr(function, "_loop_scope", None) is None:
            patch.setattr(function, "_loop_scope", "session", raising=False)
        return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> Generator[None, Any, Any]:
    """Get the logs when a test fails, while its apps are still there."""
    try:
        return (yield)
    except BaseException:
        if used := pyfuncitem.stash.get(USED_BY_TEST, None):
            used.collect_now()
        raise


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Add the logs of the apps to the report of a test that failed."""
    report = yield
    used = item.stash.get(USED_BY_TEST, None)
    if report.failed and used:
        report.sections.extend(used.sections)
    if report.when == "teardown" and used:
        # Otherwise, everything that it has stays in memory until the last test
        del item.stash[USED_BY_TEST]
    return report


def _tell(config: pytest.Config, text: str) -> None:
    """Tell what takes so long, as nobody sees anything of that otherwise."""
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    capture = config.pluginmanager.get_plugin("capturemanager")
    # Workers of pytest-xdist have no terminal
    if not reporter or not capture or reporter.verbosity < 0:
        return
    with capture.global_and_fixture_disabled():
        reporter.ensure_newline()
        reporter.write_line(text)


@pytest.fixture(scope="session")
def app_config(request: pytest.FixtureRequest) -> AppConfig:
    """Return the configuration of the app that is being tested."""
    if folder := request.config.getoption("--app"):
        folders = [folder]
    else:
        folders = [request.config.invocation_params.dir, request.config.rootpath]
    errors: list[str] = []
    build = not request.config.getoption("--app-image")
    for folder in folders:
        try:
            return AppConfig.find(folder, build=build)
        except AppNotFoundError as err:
            errors.append(str(err))
    pytest.fail(
        "\n".join(
            [*dict.fromkeys(errors), "Use --app to choose the folder of the app."]
        ),
        pytrace=False,
    )


@pytest.fixture(scope="session")
def _app_base(request: pytest.FixtureRequest, app_config: AppConfig) -> str | None:
    """Return the image to build the app with, if that is not the one it has itself."""
    base: str | None = request.config.getoption("--app-base")
    if not base:
        return None
    if not BASE.search(app_config.dockerfile.read_text(encoding="utf-8")):
        pytest.fail(
            "The Dockerfile has no `ARG BUILD_FROM`, so --app-base does nothing",
            pytrace=False,
        )
    return base


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def app_image(
    request: pytest.FixtureRequest, app_config: AppConfig, _app_base: str | None
) -> str:
    """Return the image that is being tested, after building it if needed.

    It's empty if the Supervisor builds the app itself, which the real one does.
    """
    if image := request.config.getoption("--app-image"):
        return image
    if request.config.getoption("--supervisor"):
        return ""

    # Building can take long, so first find out if it makes sense
    check_config(app_config)
    image = f"pytest-homeassistant-app-{app_config.data['slug']}"
    _tell(request.config, f"Building {app_config.data['slug']}")
    try:
        build = describe_build(app_config, _app_base)
        await build_app(app_config.folder, build, image)
    except BuildError as err:
        pytest.fail(f"The app does not build:\n{err}", pytrace=False)
    return image


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def released_app_config(
    request: pytest.FixtureRequest,
    app_config: AppConfig,
    tmp_path_factory: pytest.TempPathFactory,
) -> AppConfig:
    """Return the configuration of the app that users have now, from the store."""
    store = request.config.getoption("--app-store") or request.config.getini(
        "app_store"
    )
    if not store:
        pytest.skip(
            "Use --app-store to test an update from the version that users have"
        )
    folder = tmp_path_factory.mktemp("store") / "repository"
    try:
        config = await find_in_store(store, app_config.data["slug"], folder)
    except AppNotFoundError as err:
        pytest.fail(str(err), pytrace=False)
    check_config(config)
    if not config.image:
        pytest.skip("The app in the store does not have an image")
    return config


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def _supervisor(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    _app_base: str | None,
) -> AsyncIterator[Supervisor]:
    """Run one Supervisor for all tests."""
    instance: Supervisor
    if version := request.config.getoption("--supervisor"):
        # It needs a lot that takes time to load, also for tests that have nothing to do
        # with apps
        from .real.supervisor import RealSupervisor  # noqa: PLC0415

        homeassistant = request.config.getoption("--homeassistant")
        instance = RealSupervisor(version, homeassistant, _app_base)
        _tell(
            request.config,
            "Starting a real Home Assistant. That takes some minutes, and more the first"
            " time as it has to be downloaded.",
        )
    else:
        instance = SimulatedSupervisor()
        _tell(request.config, "Starting the simulated Supervisor")
    instance.tell = partial(_tell, request.config)
    try:
        await instance.start()
        folder = tmp_path_factory.mktemp("ssl")
        instance.certificate = create_certificate(folder, instance.host)
        yield instance
    finally:
        await run_all(instance.remove_shared_app, instance.close)


@pytest_asyncio.fixture(loop_scope="session")
async def supervisor(
    request: pytest.FixtureRequest, _supervisor: Supervisor
) -> Supervisor:
    """Provide the Supervisor of the app."""
    shared = _supervisor.shared
    # With other defaults, it's another app. So also the services of this one have to go.
    if shared and (
        "shared_app" not in request.fixturenames
        or shared.defaults != _identify_defaults(request.node)
    ):
        await _supervisor.remove_shared_app()
    await _supervisor.reset()
    return _supervisor


@pytest.fixture
def homeassistant(supervisor: Supervisor) -> HomeAssistant:
    """Provide the Home Assistant the app runs in, or a simulation of that."""
    assert supervisor.homeassistant  # noqa: S101
    return supervisor.homeassistant


@pytest.fixture
def app_defaults() -> AppDefaults:
    """Return what the app needs to start, for apps that don't by themselves.

    Override this in your `conftest.py`, with the arguments of `start_app`.
    """
    return {}


@pytest_asyncio.fixture(loop_scope="session")
async def start_app(  # noqa: PLR0913, PLR0917
    request: pytest.FixtureRequest,
    app_config: AppConfig,
    app_image: str,
    app_defaults: AppDefaults,
    supervisor: Supervisor,
    tmp_path: Path,
) -> AsyncIterator[StartApp]:
    """Provide a function to start the app, which is removed after the test."""
    used = request.node.stash[USED_BY_TEST] = UsedByTest(supervisor, tmp_path)
    start = StartApp(
        config=app_config,
        image=app_image,
        defaults=app_defaults,
        folder=request.path.parent,
        ready_timeout=request.config.getoption("--app-timeout"),
        supervisor=supervisor,
        used=used,
    )
    try:
        yield start
    finally:
        await start.remove()


@pytest_asyncio.fixture(loop_scope="session")
async def app(
    request: pytest.FixtureRequest, supervisor: Supervisor, start_app: StartApp
) -> App:
    """Provide the app, once it's ready to be used."""
    marker = request.node.get_closest_marker("app")
    instance = await start_app(**(marker.kwargs if marker else {}))
    await _wait_until_ready(instance, request.node.stash[USED_BY_TEST], supervisor.tell)
    return instance


async def _wait_until_ready(
    app: App, used: UsedByTest, tell: Callable[[str], None]
) -> None:
    """Wait until an app is ready, and get the logs if that fails."""
    loop = asyncio.get_running_loop()
    notice = loop.call_later(TELL_AFTER, tell, "Waiting until the app is ready")
    try:
        await app.wait_until_ready()
    except BaseException:
        await used.collect()
        raise
    finally:
        notice.cancel()


@pytest_asyncio.fixture(loop_scope="session")
async def shared_app(
    request: pytest.FixtureRequest, supervisor: Supervisor, start_app: StartApp
) -> App:
    """Provide an app that is shared with other tests, which saves a lot of time.

    Only use this for tests that don't change anything in the app.
    """
    if request.node.get_closest_marker("app"):
        pytest.fail("The app marker needs the `app` fixture, not `shared_app`")
    used = request.node.stash[USED_BY_TEST]
    setup = start_app.make_default_setup()
    shared = supervisor.shared
    if shared and shared.setup == setup and await shared.app.is_running():
        used.shared_app = shared.app
        # Those of the tests before this one are not what is wrong here
        shared.app.errors.clear()
        return shared.app

    # Without this, every test waits again, and shows the same log
    failed = request.config.stash.get(SHARED_APP_FAILURE, None)
    if failed and failed[1] == setup:
        pytest.fail(
            f"The shared app does not start, see the log of {failed[0]}", pytrace=False
        )

    app = await start_app()
    # From now on, it belongs to the Supervisor instead of this test
    used.own_app, used.shared_app = None, app
    supervisor.shared = SharedApp(app, setup, _identify_defaults(request.node))
    try:
        await _wait_until_ready(app, used, supervisor.tell)
    except BaseException:
        request.config.stash[SHARED_APP_FAILURE] = (request.node.nodeid, setup)
        await supervisor.remove_shared_app()
        raise
    return app


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def _browser(_supervisor: Supervisor) -> AsyncIterator[Browser]:
    """Run one browser for all tests."""
    browser = Browser(_supervisor)
    _supervisor.tell("Starting a browser")
    try:
        await browser.start()
        yield browser
    finally:
        await browser.close()


@pytest_asyncio.fixture(loop_scope="session")
async def open_page(
    request: pytest.FixtureRequest,
    _browser: Browser,
    start_app: StartApp,  # noqa: ARG001 (the pages are gone before the app is)
) -> AsyncIterator[OpenPage]:
    """Provide a function to open the app in a real browser."""
    used = request.node.stash[USED_BY_TEST]

    async def open_page(
        client: Client,
        path: str | None = None,
        *,
        auth: tuple[str, str] | None = None,
        check: bool = True,
    ) -> Page:
        page = await _browser.new_page(client, auth)
        # Before opening it, as a page that fails is one that you want to see
        used.pages.append(page)
        await _browser.open(page, client, path, check=check)
        return page

    try:
        yield open_page
    finally:
        pages = used.pages.copy()
        used.pages.clear()
        await run_all(*(page.context.close for page in pages))
