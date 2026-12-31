"""Tests for the options, fixtures and reports of the plugin, without Docker.

They run pytest in a folder with an app in it, and a Supervisor that only
pretends to start that.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
import pytest_asyncio

# The plugin only loads this one when it needs it, and pytester forgets what its tests load.
# So without this it's loaded many times, and some versions of Python crash on that.
import pytest_homeassistant_app.real.supervisor  # noqa: F401
from pytest_homeassistant_app import plugin

if TYPE_CHECKING:
    from pathlib import Path

CONFTEST = """
import asyncio
from unittest.mock import AsyncMock, Mock

import aiodocker
import pytest

from pytest_homeassistant_app import plugin
from pytest_homeassistant_app.real import supervisor as real
from pytest_homeassistant_app.supervisor import Supervisor


class FakeApp:
    def __init__(self, setup):
        self.setup = setup
        self.config = setup.config
        self.wait_until_ready = AsyncMock()
        self.earlier_logs = []
        self.errors = {}

    async def is_running(self):
        return not self.setup.options.get("stopped")

    async def logs(self):
        if self.setup.options.get("gone"):
            raise aiodocker.DockerError(404, "No such container")
        return "This is the log"


class FakeSupervisor(Supervisor):
    homeassistant = "Home Assistant"
    host = "localhost"

    def __init__(self, *versions):
        self.versions = versions
        self.apps = 0

    async def start(self):
        print("Supervisor started", *self.versions)

    async def close(self):
        print("Supervisor closed")

    async def reset(self):
        print("Supervisor reset")

    async def start_app(self, setup):
        await asyncio.sleep(0)
        app = FakeApp(setup)
        self.apps += 1
        app.number = self.apps
        if setup.options.get("broken"):
            app.wait_until_ready.side_effect = lambda: pytest.fail("Not ready")
        return app

    async def logs(self):
        return {"Log of the Supervisor": "This is another log"}

    async def remove_app(self, app):
        print("App removed")

    async def add_user(self, username, password):
        pass

    async def add_service(self, name, **data):
        pass

    async def add_secret(self, name, value):
        pass

    async def _start_service(self, name):
        pass


plugin.SimulatedSupervisor = real.RealSupervisor = FakeSupervisor
"""


# What every app has to have in its configuration
BASICS = """
arch: [aarch64, amd64]
description: An example
name: Example
slug: example
version: 1.0.0
"""


@pytest.fixture
def folder(pytester: pytest.Pytester) -> Path:
    """Provide the folder of an app, to run tests in."""
    pytester.makeconftest(CONFTEST)
    app = pytester.mkdir("example")
    (app / "Dockerfile").write_text("ARG BUILD_FROM=example\n", encoding="utf-8")
    (app / "config.yaml").write_text(
        f"""{BASICS}
map: [ssl]
options:
  greeting: Hello
schema:
  greeting: str
  one: int?
  two: int?
  # These tell the fake Supervisor what goes wrong with the app
  broken: bool?
  gone: bool?
  stopped: bool?
""",
        encoding="utf-8",
    )
    return app


@pytest.mark.usefixtures("folder")
def test_starts_the_app(pytester: pytest.Pytester) -> None:
    """The marker and the defaults are combined, for tests that are just async."""
    pytester.makepyfile("""
        from pathlib import Path

        import pytest

        @pytest.fixture
        def app_defaults():
            return {"options": {"one": 1, "two": 2}, "ports": {"80": 80}}

        @pytest.mark.app(options={"two": 3}, files={"/data/file": Path("here")})
        async def test_app(app):
            setup = app.setup
            assert setup.image == "image"
            assert setup.options == {"one": 1, "two": 3}
            assert setup.network == {"80/tcp": 80}
            assert setup.read_files()["/data/file"] == b"Hello"
            assert setup.read_files()["/ssl/fullchain.pem"].startswith(b"-----BEGIN")
            assert b"PRIVATE KEY" in setup.read_files()["/ssl/privkey.pem"]

        async def test_other_image(start_app):
            app = await start_app(image="other")
            assert app.setup.image == "other"
    """)
    pytester.makefile("", here="Hello")
    result = pytester.runpytest("--app-image=image", "-s", "--strict-markers")
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines_random(["*Supervisor started", "*App removed*"])
    assert result.stdout.str().count("Supervisor reset") == 2
    assert result.stdout.str().count("Supervisor closed") == 1


@pytest.mark.usefixtures("folder")
def test_shows_the_log_of_a_test_that_fails(pytester: pytest.Pytester) -> None:
    """What the app logged is in the report. That it's gone does not hide the failure."""
    pytester.makepyfile("""
        import pytest

        async def test_fails(app):
            assert False

        @pytest.mark.app(options={"broken": True})
        async def test_not_ready(app):
            pass

        @pytest.mark.app(options={"gone": True})
        async def test_gone(app):
            assert False

        def test_without_app():
            assert False
    """)
    result = pytester.runpytest("--app-image=image")
    result.assert_outcomes(failed=3, errors=1)
    assert result.stdout.str().count("Log of the app") == 3
    result.stdout.fnmatch_lines(["Not available: *No such container*"])
    assert result.stdout.str().count("This is the log") == 2
    assert result.stdout.str().count("Log of the Supervisor") == 3
    assert result.stdout.str().count("This is another log") == 3


def test_knows_where_the_loop_of_a_fixture_is_kept() -> None:
    """The plugin sets this for fixtures of users, as there is no official way to do that.

    If this fails, pytest-asyncio has changed. Look at `pytest_fixture_setup` in the
    plugin and what it does there now, and try it with `just test-versions newest`.
    """

    async def example() -> None:
        pass

    pytest_asyncio.fixture(loop_scope="session")(example)
    assert vars(example)["_loop_scope"] == "session"


@pytest.mark.usefixtures("folder")
def test_leaves_fixtures_with_the_same_name_alone(pytester: pytest.Pytester) -> None:
    """Another file can have a fixture with that name, which has its own event loop."""
    fixture = """
        import asyncio

        import pytest

        @pytest.fixture(scope="module")
        async def connection():
            return asyncio.get_running_loop()
    """
    pytester.makepyfile(
        test_with_app=f"""{fixture}
        async def test_app(supervisor, connection):
            assert connection is asyncio.get_running_loop()
    """,
        test_without_app=f"""{fixture}
        @pytest.mark.asyncio(loop_scope="module")
        async def test_other(connection):
            assert connection is asyncio.get_running_loop()
    """,
    )
    pytester.runpytest("--app-image=image").assert_outcomes(passed=2)


@pytest.mark.usefixtures("folder")
def test_shares_an_event_loop(pytester: pytest.Pytester) -> None:
    """Tests that use the Supervisor and their fixtures run in the loop it lives in."""
    pytester.makepyfile("""
        import asyncio

        import pytest

        loops = set()

        @pytest.fixture(scope="module")
        async def module():
            loops.add(asyncio.get_running_loop())

        @pytest.fixture
        async def function():
            return asyncio.get_running_loop()

        class TestApp:
            @pytest.fixture
            async def method(self):
                loops.add(asyncio.get_running_loop())
                yield
                loops.add(asyncio.get_running_loop())

            async def test_method(self, app, method):
                pass

        async def test_app(app, module, function):
            loops.add(function)
            loops.add(asyncio.get_running_loop())

        async def test_supervisor(supervisor):
            loops.add(asyncio.get_running_loop())
            assert len(loops) == 1

        async def test_other(function):
            assert asyncio.get_running_loop() not in loops
            assert asyncio.get_running_loop() is function
    """)
    pytester.runpytest("--app-image=image").assert_outcomes(passed=4)


@pytest.mark.usefixtures("folder")
def test_shares_an_app(pytester: pytest.Pytester) -> None:
    """Tests that share an app run first, and don't start another one."""
    pytester.makepyfile("""
        import pytest

        async def test_own(app):
            assert app.number == 2

        async def test_one(shared_app):
            assert shared_app.number == 1

        async def test_two(shared_app):
            assert shared_app.number == 1

        async def test_after(app):
            assert app.number == 3

        class TestLast:
            async def test_three(self, shared_app):
                assert shared_app.number == 1
    """)
    result = pytester.runpytest("--app-image=image", "-s", "-v")
    result.assert_outcomes(passed=5)
    assert result.stdout.str().count("App removed") == 3


@pytest.mark.usefixtures("folder")
def test_opens_pages(pytester: pytest.Pytester) -> None:
    """The pages of a test that fails can be seen, and are closed after it."""
    pytester.makepyfile("""
        from unittest.mock import AsyncMock

        import pytest

        from pytest_homeassistant_app import plugin

        page = AsyncMock(url="http://localhost/")

        class FakeBrowser:
            def __init__(self, supervisor):
                pass

            async def start(self):
                print("Browser started")

            async def close(self):
                print("Browser closed")

            async def new_page(self, client, auth):
                assert (client, auth) == ("client", None)
                return page

            async def open(self, given, client, path, *, check):
                assert (given, client, path, check) == (page, "client", "/", True)

        plugin.Browser = FakeBrowser

        async def test_fails(open_page):
            assert await open_page("client") is page
            assert False

        async def test_after(open_page):
            page.context.close.assert_awaited_once()
    """)
    result = pytester.runpytest("--app-image=image", "-s")
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["*Screenshot of http://localhost/*", "*page-1.png"])
    assert result.stdout.str().count("Browser closed") == 1
    assert result.stdout.str().count("Starting a browser") == 1


@pytest.mark.usefixtures("folder")
def test_forgets_what_a_test_used(pytester: pytest.Pytester) -> None:
    """Otherwise all pages and apps stay in memory, also if closing one fails."""
    pytester.makepyfile("""
        from unittest.mock import AsyncMock

        from pytest_homeassistant_app import plugin
        from pytest_homeassistant_app.report import USED_BY_TEST

        nodes = []
        used = []
        browser = AsyncMock()
        browser.new_page.return_value.context.close.side_effect = ValueError("Busy")
        plugin.Browser = lambda _supervisor: browser

        async def test_opens_a_page(open_page, request):
            nodes.append(request.node)
            used.append(request.node.stash[USED_BY_TEST])
            await open_page("client")

        def test_after():
            assert USED_BY_TEST not in nodes[0].stash
            assert used[0].pages == []
    """)
    result = pytester.runpytest("--app-image=image")
    result.assert_outcomes(passed=2, errors=1)


async def test_tells_that_an_app_is_slow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without that, it looks like it hangs."""
    app, tell = Mock(), Mock()
    app.wait_until_ready = lambda: asyncio.sleep(0.01)
    await plugin._wait_until_ready(app, Mock(), tell)
    tell.assert_not_called()
    monkeypatch.setattr(plugin, "TELL_AFTER", 0)
    await plugin._wait_until_ready(app, Mock(), tell)
    tell.assert_called_once_with("Waiting until the app is ready")


@pytest.mark.usefixtures("folder")
def test_starts_a_shared_app_again(pytester: pytest.Pytester) -> None:
    """One that stopped is replaced, and one that is not ready is not shared."""
    pytester.makepyfile("""
        import pytest

        async def test_one(shared_app):
            shared_app.setup.options["stopped"] = True

        async def test_two(shared_app):
            assert shared_app.number == 2
            assert False

        @pytest.mark.app(options={"one": 1})
        async def test_marker(shared_app):
            pass

        class TestBroken:
            @pytest.fixture
            def app_defaults(self):
                return {"options": {"broken": True}}

            async def test_broken(self, shared_app):
                pass
    """)
    result = pytester.runpytest("--app-image=image", "-s")
    result.assert_outcomes(passed=1, failed=1, errors=2)
    result.stdout.fnmatch_lines_random(["*needs the `app` fixture*", "*Not ready*"])
    assert result.stdout.str().count("This is the log") == 2


@pytest.mark.usefixtures("folder")
def test_does_not_wait_again_for_a_shared_app(pytester: pytest.Pytester) -> None:
    """One that did not start won't do that for the next test either."""
    pytester.makepyfile("""
        import pytest

        @pytest.fixture
        def app_defaults(request):
            return {"options": {"broken": "other" not in request.node.name}}

        async def test_one(shared_app):
            pass

        async def test_two(shared_app):
            pass

        async def test_other(shared_app):
            pass
    """)
    result = pytester.runpytest("--app-image=image", "-s")
    result.assert_outcomes(passed=1, errors=2)
    assert result.stdout.str().count("This is the log") == 1
    result.stdout.fnmatch_lines(["*see the log of *::test_one"])


@pytest.mark.usefixtures("folder")
def test_shares_an_app_with_the_same_defaults(pytester: pytest.Pytester) -> None:
    """A class can have other defaults, so these tests need another app."""
    pytester.makepyfile("""
        import pytest

        @pytest.fixture
        def option():
            return 0

        @pytest.fixture
        def app_defaults(option):
            return {"options": {"one": option}}

        async def test_first(shared_app):
            assert shared_app.number == 1
            shared_app.errors["http://app"] = "An error of this test"

        async def test_has_no_errors_of_others(shared_app):
            assert shared_app.number == 1
            assert not shared_app.errors

        class TestOther:
            # Something that the defaults use can be different as well
            @pytest.fixture
            def option(self):
                return 1

            async def test_second(self, shared_app):
                assert shared_app.number == 2
                assert shared_app.setup.options == {"one": 1}

            async def test_third(self, shared_app):
                assert shared_app.number == 2
    """)
    result = pytester.runpytest("--app-image=image", "-s")
    result.assert_outcomes(passed=4)
    # The reset keeps the services of an app, so the other app has to be gone by then
    steps = re.findall("App removed|Supervisor reset", result.stdout.str())
    assert steps == [
        "Supervisor reset",
        "Supervisor reset",
        "App removed",
        "Supervisor reset",
        "Supervisor reset",
        "App removed",
    ]


@pytest.mark.usefixtures("folder")
def test_has_one_app_at_a_time(pytester: pytest.Pytester) -> None:
    """An app that is started replaces the one before it, as both have the same name."""
    pytester.makepyfile("""
        async def test_two_apps(start_app, capsys):
            await start_app()
            assert "App removed" not in capsys.readouterr().out
            await start_app()
            assert capsys.readouterr().out.count("App removed") == 1
    """)
    result = pytester.runpytest("--app-image=image", "-s")
    result.assert_outcomes(passed=1)


def test_merges_groups_of_options(pytester: pytest.Pytester, folder: Path) -> None:
    """A test can change one option in a group, and keeps the others."""
    (folder / "config.yaml").write_text(
        f"{BASICS}schema: {{database: {{host: str, password: str}}}}\n",
        encoding="utf-8",
    )
    pytester.makepyfile("""
        import pytest

        @pytest.fixture
        def app_defaults():
            return {"options": {"database": {"host": "one", "password": "secret"}}}

        @pytest.mark.app(options={"database": {"host": "two"}})
        async def test_options(app):
            assert app.setup.options == {
                "database": {"host": "two", "password": "secret"}
            }
    """)
    pytester.runpytest("--app-image=image").assert_outcomes(passed=1)


@pytest.mark.usefixtures("folder")
def test_shows_a_failure_without_the_supervisor(pytester: pytest.Pytester) -> None:
    """Something that is wrong with the logs is not why the test failed."""
    pytester.makepyfile("""
        from unittest.mock import AsyncMock

        async def test_fails(app, supervisor):
            supervisor.logs = AsyncMock(side_effect=ConnectionError("Refused"))
            assert app is None
    """)
    result = pytester.runpytest("--app-image=image")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*assert *FakeApp* is None", "Not available: Refused"])


@pytest.mark.usefixtures("folder")
def test_does_not_wait_forever_for_logs(pytester: pytest.Pytester) -> None:
    """If Docker hangs, the failure of the test is still shown."""
    pytester.makepyfile("""
        import asyncio

        from pytest_homeassistant_app import report

        async def test_fails(app):
            report.COLLECT_TIMEOUT = 0.01
            app.logs = asyncio.Event().wait
            assert app is None
    """)
    result = pytester.runpytest("--app-image=image")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        ["*assert *FakeApp* is None", "Not available: TimeoutError"]
    )


@pytest.mark.usefixtures("folder")
def test_starts_apps_at_the_same_time(pytester: pytest.Pytester) -> None:
    """The last one wins, and all of them are removed."""
    pytester.makepyfile("""
        import asyncio

        async def test_apps(start_app):
            await asyncio.gather(start_app(), start_app(), start_app())
    """)
    result = pytester.runpytest("--app-image=image", "-s")
    result.assert_outcomes(passed=1)
    assert result.stdout.str().count("App removed") == 3


@pytest.mark.usefixtures("folder")
def test_leaves_out_files(pytester: pytest.Pytester) -> None:
    """A test can do without a file that all others have."""
    pytester.makepyfile("""
        import pytest

        @pytest.fixture
        def app_defaults():
            return {"files": {"/data/one": "1", "/data/two": "2"}}

        async def test_files(start_app):
            app = await start_app(files={"/data/one": None, "/data/three": "3"})
            files = app.setup.read_files()
            assert [name for name in files if "/data" in name] == [
                "/data/two", "/data/three"
            ]
    """)
    pytester.runpytest("--app-image=image").assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("store", "outcomes", "message"),
    [
        ("image: example/app", {"passed": 1}, ""),
        ("stage: stable", {"skipped": 1}, "*does not have an image*"),
        ("slug: other", {"errors": 1}, "*no app with the slug example*"),
        (None, {"skipped": 1}, "*Use --app-store*"),
    ],
)
def test_finds_what_users_have(
    pytester: pytest.Pytester,
    folder: Path,
    store: str | None,
    outcomes: dict[str, int],
    message: str,
) -> None:
    """An older version has its own configuration and image."""
    pytester.makepyfile("""
        async def test_update(start_app, released_app_config, app_config):
            app = await start_app(config=released_app_config)
            assert app.setup.image == "example/app:0.9.0"
            assert app.setup.config is released_app_config
            assert app.setup.after_update().config is app_config
            assert app.setup.after_update().image == "image"
            app = await start_app(config=released_app_config, image="other")
            assert app.setup.image == "other"
    """)
    if store:
        path = pytester.mkdir("store") / "example"
        path.mkdir()
        (path / "config.yaml").write_text(
            f"{BASICS}{store}\n".replace("1.0.0", "0.9.0"), encoding="utf-8"
        )
        pytester.makeini("[pytest]\napp_store = store")
    result = pytester.runpytest(f"--app={folder}", "--app-image=image", "-rs")
    result.assert_outcomes(**outcomes)
    result.stdout.fnmatch_lines([f"*{message}*"])


@pytest.mark.usefixtures("folder")
@pytest.mark.parametrize(
    ("arguments", "versions"),
    [
        (["--supervisor=beta"], "beta None None"),
        (["--homeassistant=2026.12.1"], "stable 2026.12.1 None"),
        (["--supervisor=2026.12.0", "--homeassistant=dev"], "2026.12.0 dev None"),
        (["--supervisor=dev", "--app-base=example/base"], "dev None example/base"),
    ],
)
def test_chooses_versions(
    pytester: pytest.Pytester, arguments: list[str], versions: str
) -> None:
    """The real Supervisor is used if there is a version or channel."""
    pytester.makepyfile("""
        async def test_app(app):
            assert app.setup.image == ""
    """)
    result = pytester.runpytest("-s", *arguments)
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines([f"*Supervisor started {versions}"])


@pytest.mark.usefixtures("folder")
def test_skips_what_is_not_possible(pytester: pytest.Pytester) -> None:
    """Tests that need the other Supervisor are skipped, and say why."""
    pytester.makepyfile("""
        from pytest_homeassistant_app import Supervisor

        def test_homeassistant(homeassistant):
            assert homeassistant == "Home Assistant"

        async def test_requests(supervisor):
            await supervisor.wait_for_request("GET", "/info")

        async def test_respond(supervisor):
            await supervisor.respond("/info", {})

        async def test_logs(supervisor):
            assert await Supervisor.logs(supervisor) == {}

        async def test_api(supervisor):
            await supervisor.api.info()
    """)
    result = pytester.runpytest("-rs")
    result.assert_outcomes(skipped=3, passed=2)
    result.stdout.fnmatch_lines_random(["*use --supervisor for that*"])


def test_needs_an_app(pytester: pytest.Pytester) -> None:
    """It tells what to do if there is no app."""
    pytester.makepyfile("def test_config(app_config): pass")
    result = pytester.runpytest()
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*found: none", "Use --app to choose the folder*"])


@pytest.mark.parametrize("folder_name", ["example", "."])
def test_finds_the_app_from_where_it_runs(
    pytester: pytest.Pytester,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    folder_name: str,
) -> None:
    """The current folder is enough, if the root folder is another one."""
    pytester.makeini("[pytest]")
    tests = folder / "tests"
    tests.mkdir()
    (tests / "test_the_config.py").write_text(
        "def test_config(app_config):\n    assert app_config.slug == 'local_example'\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(folder / ".." / folder_name)
    pytester.runpytest(tests).assert_outcomes(passed=1)


@pytest.mark.parametrize(("code", "outcomes"), [(0, {"passed": 1}), (1, {"errors": 1})])
def test_builds_the_app(
    pytester: pytest.Pytester,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    outcomes: dict[str, int],
) -> None:
    """The image is built with Docker, and the output is shown if that fails."""
    docker = pytester.mkdir("bin") / "docker"
    docker.write_text(f'#!/bin/sh\necho "Docker: $@"\nexit {code}\n', encoding="utf-8")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(docker.parent), prepend=":")
    pytester.makepyfile("""
        def test_image(app_image):
            assert app_image == "pytest-homeassistant-app-example"
    """)
    result = pytester.runpytest(f"--app={folder}", "--app-base=example/base")
    result.assert_outcomes(**outcomes)
    if code:
        result.stdout.fnmatch_lines(
            ["*does not build:", f"Docker: build *BUILD_FROM=example/base *{folder}"]
        )


@pytest.mark.parametrize("arguments", [[], ["--supervisor=stable"]])
def test_needs_a_choice_for_the_base(
    pytester: pytest.Pytester, folder: Path, arguments: list[str]
) -> None:
    """A Dockerfile that always uses the same base can't test another one."""
    (folder / "Dockerfile").write_text("FROM alpine:3.23\n", encoding="utf-8")
    pytester.makepyfile("""
        def test_image(app_image, supervisor):
            pass
    """)
    result = pytester.runpytest(f"--app={folder}", "--app-base=example", *arguments)
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*has no `ARG BUILD_FROM`*"])


def test_uses_either_a_base_or_an_image(pytester: pytest.Pytester) -> None:
    """An image is not built, so there is nothing to choose a base for."""
    result = pytester.runpytest("--app-base=example/base", "--app-image=example/app")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*Use --app-base or --app-image, and not both"])


@pytest.mark.parametrize(
    ("mode", "outcomes"), [("strict", {"failed": 1}), ("auto", {"passed": 1})]
)
def test_leaves_other_tests_alone(
    pytester: pytest.Pytester, mode: str, outcomes: dict[str, int]
) -> None:
    """A project can still choose how its async tests work, in both places."""
    pytester.makepyfile("async def test_other(): pass")
    pytester.runpytest(f"--asyncio-mode={mode}").assert_outcomes(**outcomes)
    pytester.runpytest("-o", f"asyncio_mode={mode}").assert_outcomes(**outcomes)
    pytester.makeini(f"[pytest]\nasyncio_mode = {mode}\n")
    pytester.runpytest().assert_outcomes(**outcomes)


def test_runs_async_tests_without_configuration(pytester: pytest.Pytester) -> None:
    """There is no need for a marker or option, also with other settings."""
    pytester.makepyfile("async def test_other(): pass")
    pytester.runpytest().assert_outcomes(passed=1)
    pytester.makeini("[pytest]\naddopts = -q\n")
    pytester.runpytest().assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("config", "reasons"),
    [
        ("", ["does not have Ingress", "does not have a `webui`"]),
        (
            "webui: http://[HOST]:[PORT:80]\nports: {80/tcp: null}\n",
            ["does not have Ingress", "is off by default"],
        ),
    ],
)
def test_runs_the_basics(
    pytester: pytest.Pytester, folder: Path, config: str, reasons: list[str]
) -> None:
    """The basics run without any file, and skip what an app doesn't have."""
    (folder / "config.yaml").write_text(f"{BASICS}{config}", encoding="utf-8")
    result = pytester.runpytest(
        *("--pyargs", "pytest_homeassistant_app.basics", "--app-image=image", "-rs"),
        "-k=ingress or webui",
    )
    result.assert_outcomes(skipped=3)
    result.stdout.fnmatch_lines_random([f"*{reason}*" for reason in reasons])


@pytest.mark.usefixtures("folder")
def test_runs_the_basics_in_strict_mode(pytester: pytest.Pytester) -> None:
    """A project that marks its async tests itself can still use these."""
    result = pytester.runpytest(
        *("--pyargs", "pytest_homeassistant_app.basics", "--app-image=image"),
        *("--asyncio-mode=strict", "-k=ingress or webui"),
    )
    result.assert_outcomes(skipped=3)


@pytest.mark.usefixtures("folder")
def test_shares_an_app_for_each_parameter(pytester: pytest.Pytester) -> None:
    """The defaults are another fixture for each of its parameters."""
    pytester.makepyfile("""
        import pytest

        @pytest.fixture(params=[1, 2])
        def number(request):
            return request.param

        @pytest.fixture
        def app_defaults(number):
            return {"options": {"one": 1}}

        @pytest.mark.parametrize("time", ["first", "second"])
        async def test_shared(shared_app, number, time):
            # The options are the same, but it can be connected to other services
            assert shared_app.number == number
    """)
    result = pytester.runpytest("--app-image=image", "-s")
    result.assert_outcomes(passed=4)
    assert result.stdout.str().count("App removed") == 2


@pytest.mark.usefixtures("folder")
def test_leaves_a_replaced_fixture_alone(pytester: pytest.Pytester) -> None:
    """A class can have its own, and then the other one is still that of other tests."""
    pytester.makepyfile("""
        import asyncio

        import pytest

        @pytest.fixture(scope="module")
        async def connection():
            return asyncio.get_running_loop()

        class TestApp:
            @pytest.fixture(scope="class")
            async def connection(self):
                return asyncio.get_running_loop()

            async def test_app(self, supervisor, connection):
                assert connection is asyncio.get_running_loop()

        @pytest.mark.asyncio(loop_scope="module")
        async def test_other(connection):
            assert connection is asyncio.get_running_loop()
    """)
    pytester.runpytest("--app-image=image").assert_outcomes(passed=2)


@pytest.mark.usefixtures("folder")
def test_uses_a_fixture_that_is_extended(pytester: pytest.Pytester) -> None:
    """A fixture can ask for the one that it replaces, so both are in the same loop."""
    pytester.makepyfile("""
        import asyncio

        import pytest

        @pytest.fixture(scope="module")
        async def connection():
            return asyncio.get_running_loop()

        class TestApp:
            @pytest.fixture(scope="class")
            async def connection(self, connection):
                assert connection is asyncio.get_running_loop()
                return connection

            async def test_app(self, supervisor, connection):
                assert connection is asyncio.get_running_loop()
    """)
    pytester.runpytest("--app-image=image").assert_outcomes(passed=1)


@pytest.mark.usefixtures("folder")
def test_does_not_mark_tests_that_are_not_async(pytester: pytest.Pytester) -> None:
    """These would get a warning, for something that nobody did."""
    pytester.makepyfile("def test_something(supervisor): pass")
    result = pytester.runpytest("--app-image=image", "-W", "error")
    result.assert_outcomes(passed=1, warnings=0)


@pytest.mark.usefixtures("folder")
def test_has_a_time_limit_for_one_test(pytester: pytest.Pytester) -> None:
    """One test can need more than all others, and all of them more than the default."""
    pytester.makepyfile("""
        import pytest

        async def test_default(app):
            assert app.setup.ready_timeout == 9

        class TestSlow:
            @pytest.fixture
            def app_defaults(self):
                return {"timeout": 20}

            async def test_all(self, app):
                assert app.setup.ready_timeout == 20

            @pytest.mark.app(timeout=30)
            async def test_one(self, app):
                assert app.setup.ready_timeout == 30
    """)
    result = pytester.runpytest("--app-image=image", "--app-timeout=9")
    result.assert_outcomes(passed=3)


@pytest.mark.usefixtures("folder")
def test_tells_what_takes_long(pytester: pytest.Pytester) -> None:
    """Starting can take a minute, and nobody sees anything of that otherwise."""
    pytester.makepyfile("async def test_app(app): pass")
    line = "Starting the simulated Supervisor"
    assert line in pytester.runpytest("--app-image=image").stdout.str()
    assert line not in pytester.runpytest("--app-image=image", "-q").stdout.str()
    result = pytester.runpytest("--supervisor=stable")
    result.stdout.fnmatch_lines(["Starting a real Home Assistant*"])


def test_checks_the_configuration_before_building(
    pytester: pytest.Pytester, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody wants to wait for a build, to find out that it makes no sense."""
    monkeypatch.setenv("PATH", "")
    (folder / "config.yaml").write_text(f"{BASICS}timeout: never\n", encoding="utf-8")
    pytester.makepyfile("def test_image(app_image): pass")
    result = pytester.runpytest(f"--app={folder}")
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*does not accept the config.yaml*'timeout'*"])
