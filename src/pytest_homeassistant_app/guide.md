# Testing a Home Assistant App

This is everything there is to know to write tests for a Home Assistant App
(formerly known as an add-on) with `pytest-homeassistant-app`. It comes with the
package, so it always describes the version you have:

```shell
python -m pytest_homeassistant_app
```

That also prints a reference after this guide, with the arguments and defaults of
everything.

## How it works

A test starts your app in a container, and uses it from the outside, like Home
Assistant and its users do. There are two ways to run the same tests:

|                | Simulated (default)                        | Real (`--supervisor`)                                 |
| -------------- | ------------------------------------------ | ----------------------------------------------------- |
| What runs      | A small simulation of the Supervisor       | The official Supervisor and Home Assistant            |
| Ready in       | Seconds                                    | A few minutes                                         |
| Good for       | Everything the app does by itself          | Discovery, integrations, and trying upcoming versions |
| Tests can also | Change answers, add services, see requests | Use Home Assistant                                    |
| What it needs  | Docker                                     | Docker on Linux, that allows privileged containers    |

If the Supervisor you chose can't do what a test needs, pytest skips that test and tells you
why. So write one set of tests, run it all the time with the simulated Supervisor, and once in
a while in a real Home Assistant.

## Start here

Install it next to your tests, and put this in `tests/test_app.py` in the
repository of your app:

```python
from pytest_homeassistant_app import App
from pytest_homeassistant_app.basics import *  # noqa: F403


async def test_shows_the_title(app: App) -> None:
    """The app shows its own page in Home Assistant."""
    response = await app.ingress.get("/")
    assert "<title>My app</title>" in response.text
```

Then run it:

```shell
pytest                                      # With the simulated Supervisor
pytest --supervisor stable                  # In a real Home Assistant
pytest -k title -x                          # Just one test
pytest -vv -rs --durations=10               # Shows each test, what was skipped, and what is slow
pytest --pyargs pytest_homeassistant_app.basics   # Only the basics, without any file
```

Tests are plain `async def` functions, without a marker. Your fixtures can be async too, with
a normal `@pytest.fixture`. Only if your project has `asyncio_mode = strict`, mark these tests
with `@pytest.mark.asyncio`, and use `@pytest_asyncio.fixture` for async fixtures.

The import of the basics adds these tests, which every app should pass:

- `test_starts_and_stops`: it gets ready, which includes its health check, and stops with exit code 0.
- `test_has_what_it_asks_for`: it really has the folders, privileges and parts of the
  host that are in its `config.yaml`.
- `test_direct_access`: it works without Ingress, on [its own ports](#its-own-ports). That
  includes those that are off by default, and it runs with the `ssl` option off and on.
- `test_ingress`: its page opens through Ingress, with all scripts, styles and images that
  it links to.
- `test_ingress_port_is_private`: only Home Assistant gets an answer on the port for Ingress,
  as others would get in without a login.
- `test_updates`: the version that users have now can be updated to this one, and still
  works after that. Needs `--app-store`.
- `test_uses_its_ports`: something listens on each port that is published by default. If
  that depends on an option, turn the port off in [`app_defaults`](#starting-the-app).
- `test_watchdog`: the Supervisor sees that it works, if it has a `watchdog`.
- `test_webui`: the button to open its web interface works, if it has that. It may ask
  for a login.
- `test_works_in_a_browser`: its page has no errors in a real browser. Needs the
  [`browser` extra](#pages).

## Options

| Option                    | What it does                                                                                                                                    |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `--app FOLDER`            | The folder with the `config.yaml` of the app, or its parent. By default, it looks in the current folder, and then in the root folder of pytest. |
| `--app-image IMAGE`       | Test this image, instead of building the app.                                                                                                   |
| `--app-timeout SECONDS`   | How long the app can take to get ready. The default is 120. One test can have [its own](#starting-the-app).                                     |
| `--app-store STORE`       | Where users get the app: a Git repository or a folder, to test [updates](#updating-the-app).                                                    |
| `--app-base IMAGE`        | Build the app with this base image, instead of the one in its `Dockerfile`.                                                                     |
| `--supervisor VERSION`    | Use a real one: a version, or a channel: `stable`, `beta` or `dev`.                                                                             |
| `--homeassistant VERSION` | The version or channel of Home Assistant, if it isn't that of the Supervisor.                                                                   |

You can put the store in `pytest.ini`, as it's always the same:

```ini
[pytest]
app_store = https://github.com/hassio-addons/repository
```

The folder of the app has its `config.yaml` and `Dockerfile`. You don't need a
configuration for pytest, but with an empty `pytest.ini` next to that folder, it
works from everywhere in the repository.

The app is built from its folder with Docker, once for all tests. In a real Home
Assistant, the Supervisor builds it. An image that is only on your machine, like one that
was just built, works in both.

## Fixtures

| Fixture               | Type            | What it is                                                                                  |
| --------------------- | --------------- | ------------------------------------------------------------------------------------------- |
| `app`                 | `App`           | The app, started and ready to be used. Most tests only need this one.                       |
| `start_app`           | `StartApp`      | A function to start the app yourself, for when it should not get ready.                     |
| `supervisor`          | `Supervisor`    | The Supervisor the app runs under.                                                          |
| `homeassistant`       | `HomeAssistant` | The Home Assistant that the app is in. With the simulated Supervisor, that is a simulation. |
| `app_config`          | `AppConfig`     | What is in the `config.yaml` of the app.                                                    |
| `app_image`           | `str`           | The image that is tested. It's empty if the Supervisor builds it.                           |
| `app_defaults`        | `AppDefaults`   | What the app always needs to start. Override it in your `conftest.py`.                      |
| `shared_app`          | `App`           | An app that is shared by all tests that use this. See [below](#sharing-an-app).             |
| `open_page`           | `OpenPage`      | A function to open the app in a real browser. See [below](#pages).                          |
| `released_app_config` | `AppConfig`     | The app that users have now. Skips the test without `--app-store`.                          |

Every test gets a new app, without the data of the one before, unless it uses `shared_app`.

## Starting the app

The app starts with the default options and ports of its `config.yaml`. The `app`
marker changes that for the `app` fixture:

```python
from pathlib import Path

import pytest

from pytest_homeassistant_app import App


@pytest.mark.app(
    options={"log_level": "debug", "ssl": True},
    ports={"80/tcp": 8080},
    files={
        "/config/settings.yaml": "title: Mine\n",
        "/config/theme.css": Path("files/theme.css"),
        "/share/music": Path("files/music"),
    },
)
async def test_uses_my_settings(app: App) -> None:
    """The app uses the settings of the user."""
    assert "Mine" in (await app.ingress.get("/")).text
```

- `options` are added to the default ones of the app, also inside groups. A list is replaced.
- `old_options` are those that the user saved with an older version. See
  [below](#migrating-options).
- `ports` are published if they have a number, and not if it's `None`, the same as in
  `config.yaml`. The simulated Supervisor ignores which number it is and uses one that is
  free, so tests never get in the way of each other. That's why you ask the app for a port
  with `app.port(80)`, by the number it has inside the app.
- `files` are there before the app starts. The path is the one that they have inside the
  app, so it has to be in one of the folders of the `map` in its `config.yaml`, like
  `/config`, `/share` or `/homeassistant`. The folder `/data` is always there. The content is
  a `str`, `bytes`, or the `Path` of a file or a whole folder. A relative path starts at the
  folder of the test.
- `env` adds environment variables, which only the simulated Supervisor can do.
- `timeout` is how many seconds the app can take to get ready, instead of `--app-timeout`.

If the app can't start without some of these, give all tests a default in `conftest.py`. The
basics use that as well. It can have `options`, `ports`, `files`, `env` and `timeout`:

```python
import pytest

from pytest_homeassistant_app import AppDefaults


@pytest.fixture
def app_defaults() -> AppDefaults:
    """The app doesn't start without a password."""
    return {"options": {"password": "secret"}}
```

What a test asks for is added to these defaults, also for `files`. Something with the same
name replaces the default one, and `files={"/data/database.db": None}` leaves one out.

A marker can't use fixtures. If a test has to make a file first, use `start_app`:

```python
import sqlite3
from pathlib import Path

from pytest_homeassistant_app import StartApp


async def test_opens_a_database(start_app: StartApp, tmp_path: Path) -> None:
    """The user has a database already."""
    database = tmp_path / "home.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE rooms (name TEXT)")

    app = await start_app(files={"/share/home.db": database})
    await app.wait_until_ready()
    assert "rooms" in (await app.ingress.get("/")).text
```

If something has to be there before the app starts, like a user or a service, use
`supervisor` in a fixture. That works for `app` as well if the fixture is `autouse`, as
pytest runs those first:

```python
import pytest

from pytest_homeassistant_app import Supervisor


@pytest.fixture(autouse=True)
async def mqtt(supervisor: Supervisor) -> None:
    """The app needs an MQTT broker."""
    await supervisor.start_service("mqtt")
```

To start the app in the test itself, give the arguments of the marker to `start_app`, like
`options`, `ports` and `files`. It doesn't wait until the app is ready. So call
`await app.wait_until_ready()` if it should get ready, or wait for something else:

```python
from pytest_homeassistant_app import StartApp


async def test_stops_without_a_password(start_app: StartApp) -> None:
    """The app tells what is wrong when it has no password."""
    app = await start_app(options={"password": ""})
    assert await app.wait_for_exit() != 0
    assert "Set a password" in await app.logs()
```

The Supervisor checks the options before it starts the app. If it refuses these, `start_app`
fails the test with the reason. To test that your `schema` refuses something, expect that:

```python
import pytest

from pytest_homeassistant_app import StartApp


async def test_refuses_a_short_password(start_app: StartApp) -> None:
    """The user can't save a password that is too short."""
    with pytest.raises(pytest.fail.Exception, match="password"):
        await start_app(options={"password": "a"})
```

Every call starts a new app with its own data. There can only be one app at a time, so the one
that the test started before it is removed first.

### Sharing an app

Starting an app can take a while. Tests that don't change anything can share one, with the
default options:

```python
from pytest_homeassistant_app import App


async def test_shows_the_title(shared_app: App) -> None:
    """The page has the name of the app."""
    assert "My app" in (await shared_app.ingress.get("/")).text


async def test_has_an_api(shared_app: App) -> None:
    """The API tells which version it is."""
    assert "version" in (await shared_app.ingress.get("/api")).json()
```

In each file, the tests that use `shared_app` run before the others. There can only be one app
at a time, so it's removed as soon as a test needs an app of its own. A service that was
started for the shared app stays as long as the app, so `start_service` in a fixture gives the
same one to all of these tests.

To save more time, install
[pytest-xdist](https://pytest-xdist.readthedocs.io/) and run tests in parallel, with
something like `pytest -n 2`. Each of these gets a Supervisor, shared app, services and browser of
its own, so it helps most if you have many tests that start an app. Only one of them can use the
network of Home Assistant, and the others start a Docker of their own for that. On a machine that
can't do that, these skip the tests that use Ingress.

### Changing options

A user can change the options of an app, which gets them when it starts again:

```python
from pytest_homeassistant_app import App


async def test_gets_another_title(app: App) -> None:
    """The title is not only used the first time."""
    await app.set_options({"title": "Ours"})
    await app.restart()
    assert "Ours" in (await app.ingress.get("/")).text
```

An option can also be in the `secrets.yaml` of Home Assistant. Use
`await supervisor.add_secret("my_password", "secret")` before the app starts, and give the app
`options={"password": "!secret my_password"}`. A real Supervisor only looks for new secrets each
minute, so there an app with such an option has to wait for that.

### Migrating options

When an app is updated, the Supervisor keeps all options that the user has saved, also
those that are not in the schema anymore. The app can still read these with the API, like
bashio does, but they're not in `/data/options.json`. So this is how to test that the
app moves them to their new place:

```python
import pytest

from pytest_homeassistant_app import App


@pytest.mark.app(old_options={"seed": "secret", "log_level": "info"})
async def test_migrates_the_password(app: App) -> None:
    """The option `seed` became `password`, and the user keeps it."""
    options = await app.current_options()
    assert options["password"] == "secret"
    assert "seed" not in options

    await app.restart()
    assert '"password": "secret"' in await app.read_file("/data/options.json")
```

`current_options()` returns what the Supervisor has now, so after the app has changed
them. `app.options` still has those it was started with, and `app.config.options` the
default ones. To test the migration of other data, start the app with old `files`.

The Supervisor doesn't start an app if it needs an option that isn't there, or if an old
value is not valid anymore. That's before the app can migrate anything, so give a new
option a default or make it optional.

### Input

An app with `stdin: true` can get input from the `hassio.app_stdin` action of Home Assistant,
which `write_stdin` does as well. That always is JSON, with a line for each time. So a text has
quotes around it, and a `dict` is an object:

```python
from pytest_homeassistant_app import App


async def test_listens(app: App) -> None:
    """An automation can tell the app what to do."""
    await app.write_stdin({"command": "reload"})
    await app.wait_for_log("Reloading")
```

### Updating the app

`test_updates`, one of the basics, starts the version that is in the store, updates it, and
checks that it still works. It needs to know the store, so use `--app-store`.

Use `released_app_config` to test what happens with the data of a user. The older version
starts with its own `config.yaml`, so with the options, ports and folders that it had:

```python
import pytest

from pytest_homeassistant_app import AppConfig, StartApp


async def test_keeps_the_items(
    start_app: StartApp, released_app_config: AppConfig
) -> None:
    """The database is migrated."""
    app = await start_app(config=released_app_config, options={"title": "Mine"})
    await app.wait_until_ready()
    await app.ingress.post("/api/items", json={"name": "One"})

    await app.update()
    assert "One" in (await app.ingress.get("/api/items")).text
    assert (await app.current_options())["title"] == "Mine"


@pytest.mark.parametrize("version", ["4.2.0", "5.0.0"])
async def test_updates_from_long_ago(start_app: StartApp, version: str) -> None:
    """Users don't always update right away."""
    app = await start_app(image=f"ghcr.io/example/my-app:{version}")
    await app.wait_until_ready()
    await app.update()
```

An image that isn't there yet is downloaded.

## Using the app

`app` has these:

| Member                               | What it does                                                                                    |
| ------------------------------------ | ----------------------------------------------------------------------------------------------- |
| `ingress`                            | A client for the app like users see it in Home Assistant, logged in as the owner.               |
| `await ingress_as("someone")`        | The same for another user. See [below](#other-users).                                           |
| `port(80)`                           | A client for a published port, by its number inside the app.                                    |
| `webui`                              | A client for the button to open the web interface, so for the `webui` of its configuration.     |
| `address("53/udp")`                  | The host and number of a published port, for anything else than HTTP.                           |
| `await find_unused_ports()`          | Returns the ports that nothing listens on, or only for the app itself, with the reason.         |
| `await find_ports_without_ipv6()`    | Returns the ports that are only there for IPv4, if it uses the network of the host.             |
| `await logs()`                       | Everything it logged since it started the last time.                                            |
| `await wait_for_log("text")`         | Waits until it logs something, `times=2` for the second time since it started.                  |
| `await wait_for_exit()`              | Waits until it stops by itself, and returns the exit code.                                      |
| `await wait_until_ready()`           | Waits until the app is ready. See [below](#when-an-app-is-ready).                               |
| `await run("ls", "/data")`           | Runs a command in it that has to work, and returns the output.                                  |
| `await read_file("/data/x")`         | Returns the content of a text file.                                                             |
| `await read_bytes("/data/x")`        | Returns the content of any other file, like a database.                                         |
| `await stop()`                       | Stops it like the Supervisor does, and returns the exit code.                                   |
| `await restart()`                    | Restarts it like a user does, and waits until it's ready. Only what is in its folders is kept.  |
| `await set_options({...})`           | Changes options like a user does. It gets them when it restarts.                                |
| `await current_options()`            | Returns the options the Supervisor has now, which the app can have changed.                     |
| `await update()`                     | Updates it to the version that is tested. See [below](#updating-the-app).                       |
| `await restore_backup()`             | Makes a backup of it, and restores that. Needs a real Supervisor.                               |
| `await health()`                     | Returns what Docker says: `starting`, `healthy`, `unhealthy`, or `None` without a health check. |
| `await wait_for_health("unhealthy")` | Waits until Docker says that.                                                                   |
| `await run_health_check()`           | Runs the health check right now, and returns if it's happy.                                     |
| `await write_stdin("text")`          | Sends a line to its standard input, like the `hassio.app_stdin` action. See [below](#input).    |
| `await access()`                     | Returns the `Access` that the app really has.                                                   |
| `await is_running()`                 | Tells if it runs.                                                                               |
| `await exit_code()`                  | Returns the exit code, once it has stopped.                                                     |
| `config`, `options`                  | What is in its `config.yaml`, and the options it was started with.                              |

A client sends requests, with paths that are relative to the app. It's a small layer on
[aiohttp](https://docs.aiohttp.org/) that reads the response for you:

```python
from pytest_homeassistant_app import App


async def test_api(app: App) -> None:
    """Items can be added, and changes are sent right away."""
    response = await app.port(80).post("/api/items", json={"name": "One"})
    assert response.status == 201
    assert response.json() == {"id": 1}

    async with app.ingress.websocket("/ws") as websocket:
        await websocket.send_str("ping")
        assert await websocket.receive_str(timeout=5) == "pong"


async def test_form(app: App) -> None:
    """The page after saving a form shows what was entered."""
    response = await app.ingress.post("/settings", data={"title": "Mine"})
    assert response.url.endswith("/settings/saved")
    assert "Mine" in response.text
```

- A `Client` has `get`, `post`, `put`, `patch`, `delete`, `request("HEAD", ...)` for
  anything else, and `websocket`, which gives the WebSocket of aiohttp. They take what
  aiohttp takes, like `json`, `data`, `params`, `headers` and `allow_redirects`.
- Each request is that of a new visitor, without the cookies of the one before it. Use
  `new_session()` for [one that stays logged in](#logging-in).
- `auth=("user", "password")` sends a login as basic authentication, so in the
  `Authorization` header. It doesn't fill in a form.
- `stream("GET", "/events")` is for an answer that never ends. It gives the response of
  aiohttp as soon as it starts: `async with client.stream(...) as response`.
- A `Response` has `status`, `ok`, `text`, `json()`, `headers`, `body`, and the `url`
  after redirects. For a page, `visible_text` is what people read on it, and `describe()` has
  that in short, for the message of an assert. A status like 404 or 500 is not an error by
  itself.
- Ports use SSL if the app has an option `ssl` that is on. For something else, use
  `port(443, ssl=True)`. An app that maps `ssl` always has a certificate there, that
  the client trusts: `/ssl/fullchain.pem` and `/ssl/privkey.pem`. To use another one,
  or a broken one, put it there with `files`. For an app that makes its own certificate,
  use `port(443, ssl=True, verify=False)`.
- Requests to `ingress` come from 172.30.32.2 for the app, like the real ones, and
  have the same headers. Those to a `port` come from another address.

### Logging in

An app with a login form gives a cookie to who gets in. A client forgets that after each
request, and `new_session()` returns one that keeps it:

```python
from pytest_homeassistant_app import App


async def test_logs_in(app: App) -> None:
    """Someone who has logged in can add an item."""
    visitor = app.port(80).new_session()
    await visitor.post("/login", data={"username": "me", "password": "secret"})
    assert (await visitor.post("/api/items", json={"name": "One"})).ok

    # Without the cookie, it's someone else
    assert (await app.port(80).get("/api/items")).status == 401
```

`new_session({"name": "value"})` starts with these cookies.

### Other users

`ingress` is logged in as the owner of Home Assistant. To test what the app does for someone
else, open it as that user. Ingress tells the app who it is, in headers like
`X-Remote-User-Name`:

```python
from pytest_homeassistant_app import App


async def test_keeps_lists_apart(app: App) -> None:
    """Everyone has their own list."""
    someone = await app.ingress_as("someone")
    await someone.post("/api/items", json={"name": "Mine"})
    assert "Mine" in (await someone.get("/api/items")).text
    assert "Mine" not in (await app.ingress.get("/api/items")).text
```

They are not an admin, unless you use `admin=True`. An app only lets in admins by default,
and others get a 403. It needs `panel_admin: false` in its `config.yaml` to be for everyone.
The Supervisor remembers that of each user, so use another name for someone who is an admin.

Nobody else may use the port for Ingress, as the app does not ask for a login there.
`await check_ingress_port(app)` tests that, which is one of the basics.

### Its own ports

An app with Ingress often has a port as well, for people who want to open it without Home
Assistant. That is off by default, so it's easy to miss when it breaks. One of the basics turns
all of these ports on, with other numbers than they have in the app, and then uses
`check_direct_access`. You can use that for other options as well:

```python
import pytest
from pytest_homeassistant_app import App, Supervisor, check_direct_access


@pytest.mark.app(ports={"80": 18000}, options={"ssl": True, "theme": "dark"})
async def test_has_a_dark_theme(app: App, supervisor: Supervisor) -> None:
    """The port works with the other theme."""
    await check_direct_access(supervisor, app)
```

It fails if:

- A port gives a server error, a page that [misses something](#pages), or a redirect that goes
  nowhere. Like one with the number that the port has inside the app.
- It asks for a login with `auth_api: true` in the `config.yaml`, and lets in others than the
  users of Home Assistant.
- The app has an option called `ssl`, and nothing listens on any of its ports. Or that option is
  on, and none of the ports uses the certificate of the user.
- The app uses the network of the host, and a port is only there for IPv4.

A port that isn't a web server is fine, and so is a page that the app refuses to show. Without an
option called `ssl`, all ports may be closed, as they can depend on something else. And an app
that doesn't ask for a login at all can be right, so test with [`check_login`](#the-supervisor)
that yours does.

The basic test leaves a port off if `app_defaults` has `None` for it.

### When an app is ready

An app is ready when its health check is happy, Ingress answers, and something listens on all of
its ports. The `app` fixture waits for that, and so do `restart` and `update`. It runs the
health check by itself for that, as Docker can wait for half a minute before it does.

A port can also be closed on purpose, like when an option is off. So a port that stays closed
for 20 seconds doesn't matter anymore. If nothing of the app answers at all, that takes 60
seconds. Use `find_unused_ports()` to test that all ports are in use.

If the app has no health check, Ingress or published ports, it is ready after running for 10
seconds. And an app with `startup: once` is ready when it has stopped without an error.

An app that keeps giving the same server error won't get better. So the test doesn't wait for
all of `--app-timeout` then, but for a quarter of it. Give a slow app that starts with errors
more time, for all tests with `app_defaults` or for one test with the marker:
`@pytest.mark.app(timeout=600)`.

### Pages

A page that opens can still be broken, mostly with Ingress. `check_page` also loads what the
page links to, and fails if something is missing or not below the address of the app:

```python
from pytest_homeassistant_app import App, check_page


async def test_has_working_settings(shared_app: App) -> None:
    """The settings have all of their scripts and styles."""
    await check_page(shared_app.ingress, "/settings")
```

For a page that needs a login with basic authentication, use `auth=("me", "secret")`.

To see what scripts do, open it in a real browser. That needs another package:

```shell
pip install "pytest-homeassistant-app[browser]"
```

```python
from pytest_homeassistant_app import App, OpenPage


async def test_adds_an_item(app: App, open_page: OpenPage) -> None:
    """A user can add an item, and sees it right away."""
    page = await open_page(app.ingress)
    await page.get_by_label("Name").fill("Milk")
    await page.get_by_role("button", name="Add").click()
    await page.get_by_text("Milk").wait_for()
```

There is no need to install a browser, as it runs in a container. The page is one of
[Playwright](https://playwright.dev/python/docs/api/class-page). `open_page` fails if
something of the app can't be loaded or a script has an error, unless you use
`check=False`. A script that gets a 401 or 501 is fine, as that is how it finds out that
nobody is logged in, or that something isn't supported. When a test fails, the report has the
path of a screenshot.

Use `auth=("me", "secret")` for a page with basic authentication. For a login form, fill that
in. After that, the page is logged in and the test is not: a client has its own cookies, and
`page.request` of Playwright sends requests from the test, where the address of the page
doesn't exist. So let the page itself ask for something, or give its cookies to a client:

```python
from pytest_homeassistant_app import App, OpenPage


async def test_adds_an_item_after_login(app: App, open_page: OpenPage) -> None:
    """The form logs in the user, and then the API can be used."""
    page = await open_page(app.port(80), "/login")
    await page.get_by_label("Username").fill("me")
    await page.get_by_label("Password").fill("secret")
    await page.get_by_role("button", name="Log in").click()
    await page.get_by_text("Welcome").wait_for()

    script = "async () => (await fetch('/api/items')).status"
    assert await page.evaluate(script) == 200

    cookies = {
        cookie["name"]: cookie["value"] for cookie in await page.context.cookies()
    }
    visitor = app.port(80).new_session(cookies)
    assert (await visitor.get("/api/items")).ok
```

### Health

The `app` fixture waits until the health check is happy, and shows what it said if that
doesn't happen. To test that the health check notices a problem, cause one. Docker only
runs it every now and then, so run it yourself:

```python
from pytest_homeassistant_app import App


async def test_notices_that_the_database_is_gone(app: App) -> None:
    """The health check looks further than the web server."""
    assert await app.run_health_check()
    await app.run("pkill", "mariadbd")
    assert not await app.run_health_check()
```

`health()` can still be `starting` when the app is ready, because Docker didn't look yet. Use
`await app.wait_for_health("healthy")` if a test is about what Docker says.

The `HEALTHCHECK` is in the `Dockerfile` of the app. Without one, `health()` is `None`, and
`run_health_check()` and `wait_for_health()` fail the test.

The `watchdog` in the `config.yaml` is something else: an address that the Supervisor asks for,
to restart the app if that doesn't work. `await check_watchdog(app)` does the same once, which is
one of the basics.

### What the app can access

`access()` tells what the app really has while it runs. That comes from the kernel, not
from a configuration:

```python
from pytest_homeassistant_app import App, check_access


async def test_has_what_it_asks_for(app: App) -> None:
    """All that is in its configuration works out."""
    await check_access(app)


async def test_can_find_devices(app: App) -> None:
    """The app sees the network that the devices are on."""
    access = await app.access()
    assert access.host_network
    assert "NET_ADMIN" in access.capabilities
```

An `Access` has:

- `capabilities`: what it's allowed to do, like `NET_ADMIN`.
- `mounts`: the folders that are mounted, and for each of them if the app can write to it.
- `file_systems`: the kind of each of those, like `tmpfs`.
- `host_network`, `host_pid`, `host_ipc` and `host_uts`: what it shares with the host. The
  simulated Supervisor never shares anything, so a test that uses these is skipped without
  `--supervisor`.

`check_access` compares all of that to the `config.yaml`, in both directions: it also fails
if an app shares something with the host, or can write to a folder, without asking for it.

## The Supervisor

```python
from pytest_homeassistant_app import App, StartApp, Supervisor, check_login


async def test_only_lets_in_users(app: App, supervisor: Supervisor) -> None:
    """The port needs a login of Home Assistant."""
    await check_login(supervisor, app.port(80))


async def test_uses_mqtt(supervisor: Supervisor, start_app: StartApp) -> None:
    """The app finds the MQTT broker by itself."""
    await supervisor.add_service("mqtt", host="core-mosquitto", port=1883)
    app = await start_app()
    await app.wait_for_log("Connecting to core-mosquitto")


async def test_announces_itself(app: App, supervisor: Supervisor) -> None:
    """The app tells which integration can use it."""
    request = await supervisor.wait_for_request("POST", "/discovery")
    assert request.json()["service"] == "my_integration"
```

`check_login` adds a user, and checks three things: without a login and with a wrong
password the app gives a 401, and with the right login it works. It takes any client, so
a port with SSL is fine. Use its `path` if the app has pages that are open.

| Member                                         | Works with | What it does                                                                                                    |
| ---------------------------------------------- | ---------- | --------------------------------------------------------------------------------------------------------------- |
| `await add_user("me", "secret")`               | Both       | Adds a user, for apps that use the login of Home Assistant.                                                     |
| `await add_secret("name", "value")`            | Both       | Adds something to the `secrets.yaml` of Home Assistant, for [an option](#changing-options).                     |
| `await start_service("mqtt")`                  | Both       | Starts a real MQTT broker (`mqtt`) or MariaDB database (`mysql`), and returns the `Service`.                    |
| `await add_service("mqtt", host="...")`        | Simulated  | Only tells the app that there is a service.                                                                     |
| `await respond("/host/info", {...})`           | Simulated  | Changes an answer. Use `"POST /path"` for one method.                                                           |
| `await logs()`                                 | Both       | Returns the logs of Home Assistant and the Supervisor of this test, or what the simulated one had no answer to. |
| `api`                                          | Real       | The API of the Supervisor, as Home Assistant uses it.                                                           |
| `await requests()`                             | Simulated  | Returns everything the app asked: each `Request` has a `method`, `path`, `body` and `json()`.                   |
| `await wait_for_request("POST", "/discovery")` | Simulated  | Waits until the app asks something, and returns its last request for it.                                        |

Use `start_service` if the app needs a service that works. With `--supervisor`, that is the
official Mosquitto or MariaDB app. A `Service` has the `host`, `port`, `username` and
`password` that the app gets, and an `address` for the test itself:

```python
import asyncio

import aiomqtt

from pytest_homeassistant_app import StartApp, Supervisor


async def test_publishes_its_status(
    supervisor: Supervisor, start_app: StartApp
) -> None:
    """Others can see that the app is there."""
    mqtt = await supervisor.start_service("mqtt")
    host, port = mqtt.address
    async with aiomqtt.Client(
        host, port, username=mqtt.username, password=mqtt.password
    ) as client:
        # Before the app starts, to not miss what it sends right away
        await client.subscribe("my_app/status")
        await start_app()
        async with asyncio.timeout(60):
            message = await anext(client.messages)
        assert message.payload == b"online"
```

[aiomqtt](https://github.com/empicano/aiomqtt) doesn't come with this package, so install it
next to it.

The simulated Supervisor answers like the Supervisor of a normal system does:

- About the app itself, including changes to its options and settings, like `watchdog`.
- `/info`, and the same for everything around it, like `/core/info`, `/host/info` and
  `/supervisor/info`. There is also `/stats` for most of these, with fixed numbers.
- `/store/addons`, which only has the app itself.
- `/network/info`, with one interface `eth0` that has the address of the app.
- `/auth`, `/discovery`, and `/services`. It checks what the app sends there.
- `/core/api` and `/core/websocket`: a simulation of [Home Assistant](#home-assistant).
- Actions like `/host/shutdown`, which do nothing. Use `requests` to see that the app asked.

It also refuses the same: the app needs `hassio_api`, the right `hassio_role`, `auth_api`,
`homeassistant_api`, `services` and `discovery` in its `config.yaml`.

To change one of those, give `respond` only what is in `data` of the answer. The
`result` around it is added. For Home Assistant, give the whole answer: use a path like
`/core/api/states`, or the type of a command for the WebSocket API, like `get_states`:

```python
from pytest_homeassistant_app import StartApp, Supervisor


async def test_waits_for_the_network(
    supervisor: Supervisor, start_app: StartApp
) -> None:
    """The app doesn't stop if there is no network yet."""
    await supervisor.respond("/network/info", {"interfaces": []})
    app = await start_app()
    await app.wait_for_log("Waiting for the network")
```

What the app asks about itself always has `/addons/self/` in its path, also if the
app used its own slug. If the simulated Supervisor has no answer to something, the
app gets a 404 that says so. Use `respond` to give one. The `json()` of a request is what
the app sent: for `/discovery` that is a `service` and its `config`.

With `--supervisor`, `supervisor.api` is the client that Home Assistant uses as well:
the [aiohasupervisor](https://github.com/home-assistant-libs/python-supervisor-client)
library. So everything has a method and types:

```python
from pytest_homeassistant_app import App, Supervisor


async def test_does_not_use_much_memory(app: App, supervisor: Supervisor) -> None:
    """The app is fine with 100 MB."""
    stats = await supervisor.api.addons.addon_stats(app.config.slug)
    assert stats.memory_usage < 100_000_000
```

## Home Assistant

The app and the test use the same Home Assistant, so one sees what the other does:

```python
from pytest_homeassistant_app import App, HomeAssistant


async def test_turns_on_the_light(app: App, homeassistant: HomeAssistant) -> None:
    """The app turns on the light when someone is at the door."""
    await homeassistant.add_demo()
    await homeassistant.perform_action(
        "light.turn_off", entity_id="light.kitchen_lights"
    )
    await homeassistant.set_state("binary_sensor.door", "on")
    await homeassistant.wait_for_state("light.kitchen_lights", "on")


async def test_shows_all_devices(app: App, homeassistant: HomeAssistant) -> None:
    """The app can handle entities of any kind."""
    await homeassistant.add_demo()
    assert "Kitchen Lights" in (await app.ingress.get("/devices")).text
```

`add_demo()` adds the demo and kitchen sink integrations. These have more than 100 entities
of all kinds, with devices, areas and services. In a real Home Assistant that takes a
restart, so about half a minute.

An action only does something for an entity of an integration, like those of the demo. With
`set_state`, there is only a state: something to see for the app, that nothing is behind.

With the simulated Supervisor, Home Assistant is a simulation: it has the states, events,
services and registries of a new installation. Actions that turn on, turn off, toggle, or
set the value of an entity change its state, and others only check what they get. It can't
render templates. It can't have integrations either, so these tests are skipped, unless you
use `--supervisor`:

```python
from pytest_homeassistant_app import App, HomeAssistant


async def test_is_discovered(app: App, homeassistant: HomeAssistant) -> None:
    """Home Assistant finds the app, and can use it."""
    flow = await homeassistant.wait_for_discovery("my_integration")
    await flow.submit()
    assert flow.entry.title == "My app"
    await homeassistant.wait_for_entry("my_integration")


async def test_can_be_set_up_by_hand(app: App, homeassistant: HomeAssistant) -> None:
    """A user can add the integration, and use its entities."""
    flow = await homeassistant.start_flow("my_integration")
    await flow.submit(host=app.config.hostname, port=1)
    assert flow.errors == {"base": "cannot_connect"}

    await flow.submit(host=app.config.hostname, port=80)
    await homeassistant.wait_for_entry("my_integration")
    await homeassistant.perform_action("switch.turn_on", entity_id="switch.my_app")
    state = await homeassistant.wait_for_state("switch.my_app", "on")
    assert state.attributes["friendly_name"] == "My app"
```

Setting up an integration:

| Member                               | What it does                                                                   |
| ------------------------------------ | ------------------------------------------------------------------------------ |
| `await wait_for_discovery("domain")` | Waits until the app is discovered, and returns the `Flow` of its integration.  |
| `await start_flow("domain")`         | Starts to add an integration, and returns the `Flow`.                          |
| `await wait_for_entry("domain")`     | Waits until an integration is set up and works, and returns its `ConfigEntry`. |
| `await entries("domain")`            | Returns each `ConfigEntry` there is, of one integration or all.                |
| `await devices(entry)`               | Returns each `Device` that an integration has added.                           |
| `await entities(entry)`              | Returns each `Entity` that an integration has added.                           |
| `await reload_entry(entry)`          | Sets up an integration again.                                                  |
| `await remove_entry(entry)`          | Removes an integration.                                                        |

Using it:

| Member                                                   | What it does                                                              |
| -------------------------------------------------------- | ------------------------------------------------------------------------- |
| `await state("sensor.x")`                                | Returns the `State` of an entity right now.                               |
| `await states("sensor")`                                 | Returns each `State` there is, of one domain or all.                      |
| `await wait_for_state("sensor.x", "on")`                 | Waits until an entity has a state, and returns that `State`.              |
| `await set_state("sensor.x", "21", unit="C")`            | Sets a state, with attributes. For apps that do something with those.     |
| `await perform_action("light.turn_on", entity_id="...")` | Performs an action. With `return_response=True`, it returns the response. |
| `await add_demo()`                                       | Adds entities, devices and areas of all kinds.                            |
| `await version()`                                        | Returns the version of Home Assistant.                                    |

What these return:

| Type          | What it has                                                                                                                                                      |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Flow`        | `type` (`form`, `create_entry` or `abort`), `step`, `errors`, all of its `data`, and the `entry` once it's done. Use `await flow.submit(...)` for the next step. |
| `ConfigEntry` | `entry_id`, `domain`, `title`, `state` (like `loaded` or `setup_retry`), and the `reason` if it doesn't work.                                                    |
| `State`       | `entity_id`, `state`, which is always a `str`, and `attributes`.                                                                                                 |
| `Entity`      | `entity_id`, `unique_id`, `platform`, `device_id` and `disabled_by`.                                                                                             |
| `Device`      | `id`, `name`, `manufacturer`, `model` and `sw_version`.                                                                                                          |

For the rest of Home Assistant, there are its own APIs. These return what they give, without
types: `await get("/api/...")` and `await post("/api/...", {...})` for the REST API, and
`await call("type", key="value")` for the WebSocket API. Home Assistant raises a
`HomeAssistantError` if it can't do something.

An integration has to connect to the app from Home Assistant, not from the test. So
give it `app.config.hostname` and the port inside the app. After a test, the
integrations and users that it added are removed, and the states that it set are put back.
So are the files in the folders that the app shares with others, like `/share`. Only the files
that Home Assistant itself has open stay as they are: its database, its log, and everything in
`.storage` and `.cloud`.

## Waiting

Never use a fixed sleep. Everything that starts with `wait_` fails the test when it
takes too long, and has a `timeout` in seconds. Put `asyncio.timeout` around anything else that
can wait forever, like a message that may never come. For your own conditions:

```python
from pytest_homeassistant_app import App, wait_until


async def test_finishes_the_scan(app: App) -> None:
    """The scan is not stuck."""

    async def finished() -> bool:
        return (await app.ingress.get("/api/scan")).json()["finished"]

    await wait_until(finished, "The scan did not finish", timeout=30)
```

## Testing a base image

A base image is not an app, so test it with a small app that uses it. Its `Dockerfile` has
to start with a `BUILD_FROM`, which is what `--app-base` replaces:

```dockerfile
ARG BUILD_FROM=ghcr.io/example/base:latest
FROM ${BUILD_FROM}

COPY run.sh /
CMD ["/run.sh"]
```

```shell
docker build --tag my-base base
pytest tests --app tests/app --app-base my-base
```

Give that app options to make it do what you want to test, like one to let it crash. Use
`start_app` and wait for something it logs, as the `app` fixture waits 10 seconds for an app
that has [nothing to check](#when-an-app-is-ready).

This also tests an app with the next version of its base image, before you release that.

## When a test fails

- The report has the log of the app, below "Log of the app". Start there. With
  `--supervisor`, those of Home Assistant and the Supervisor are below it.
- **No answer of the Supervisor:** below this are the questions of the app that the
  simulated Supervisor has no answer to. An app can keep waiting for that, and never get
  ready. Use `supervisor.respond` before the app starts.
- **Ingress needs the network of Home Assistant:** this machine uses that itself, and can't
  run a second Docker in a container either. Use `--supervisor`, or another machine.
- **The app did not get ready:** the line above it says what it waits for. Either
  something in the log went wrong, or there is nothing behind a page or port. Use
  `start_app` if that's right, and wait for something else. While
  you look for the reason, `--app-timeout 20` saves you time.
- **Error 500 of a page:** the report has the path of a file with all that the app answered.
  The message itself only has the start of the text.
- **Log of the app, until start 2:** the app was started again by the test, and this is from
  before that.
- **The app stopped with exit code 1:** the log says why. If the app needs something from
  the user first, like an option or a file, give it that with `app_defaults`.
- **429 Too Many Requests:** Docker Hub only allows some downloads each hour. Wait a while, or
  use `docker login`. A real Supervisor has a Docker of its own, which gets images from a cache
  of Docker Hub first: `mirror.gcr.io`.
- **Stopping gives 143 or 137:** the app didn't handle being asked to stop, or not in
  time. The Supervisor shows such an app as failed.

## What the simulated Supervisor can't do

It is always the kind of machine that the app is for, as long as that has the processor of this
one. An app for another processor is refused, like the real one does.

It gives the app its folders, ports, privileges, limits and devices like `/dev/net/tun`. But
it never gives an app access to the machine that the tests run on. So use `--supervisor`
for apps that need `docker_api`, `full_access`, `host_network` to find other devices,
`host_pid`, `host_ipc`, `host_uts`, `host_dbus`, `journald`, `audio`, or an AppArmor profile
of their own.

An app can't write to its own standard input with the API, and the API has no devices to
choose from for an option of the kind `device`. Use `write_stdin` for the first.

It does not look at `homeassistant` in the `config.yaml` of the app. A real one refuses an app
that needs a newer version of Home Assistant than it has.

The timezone is `Etc/UTC`, also in a real one. So what an app shows does not depend on where
the tests run.

## On GitHub Actions

There is an action for it. It installs everything, and runs the tests in your
repository. If there are none, it runs the basics:

```yaml
jobs:
  test:
    name: Test (${{ matrix.supervisor || 'simulated' }})
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        supervisor: ["", stable, beta]
    steps:
      - uses: actions/checkout@v7.0.1
      - uses: frenck/pytest-homeassistant-app@main
        with:
          supervisor: ${{ matrix.supervisor }}
```

| Input            | What it does                                                          |
| ---------------- | --------------------------------------------------------------------- |
| `app`            | Same as `--app`.                                                      |
| `image`          | Same as `--app-image`.                                                |
| `base`           | Same as `--app-base`.                                                 |
| `store`          | Same as `--app-store`.                                                |
| `supervisor`     | Same as `--supervisor`. Without it, the simulated Supervisor is used. |
| `homeassistant`  | Same as `--homeassistant`.                                            |
| `args`           | Anything else for pytest, like `-k ingress` or a folder.              |
| `python-version` | The version of Python to run the tests with.                          |

## Types

Everything has types. Those with a name in this guide can be imported from
`pytest_homeassistant_app`, which has a `py.typed`, so mypy and your editor use them.
