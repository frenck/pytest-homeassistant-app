# Test Home Assistant Apps with pytest

[![Project Stage][project-stage-shield]][project-stage]
[![License][license-shield]](LICENSE.md)
[![Tests][tests-shield]][tests]

A pytest plugin that starts your Home Assistant App (formerly known as an add-on)
and tests it like it's used: through Ingress, on its ports, and with the Supervisor
and Home Assistant around it.

```python
import pytest

from pytest_homeassistant_app import App, HomeAssistant, Supervisor, check_login


async def test_shows_its_page(app: App) -> None:
    """The app opens in Home Assistant."""
    response = await app.ingress.get("/")
    assert response.ok


@pytest.mark.app(options={"ssl": True})
async def test_only_lets_in_users(app: App, supervisor: Supervisor) -> None:
    """The port of the app needs a login of Home Assistant."""
    await check_login(supervisor, app.port(80))


async def test_is_discovered(app: App, homeassistant: HomeAssistant) -> None:
    """Home Assistant finds the app, and its integration can use it."""
    flow = await homeassistant.wait_for_discovery("my_integration")
    await flow.submit()
    await homeassistant.wait_for_entry("my_integration")
```

## Why

- **It's fast.** By default, a small simulated Supervisor answers your app.
  It's there in seconds, so you can run your tests while you work.
- **It's real when you want that.** The same tests run in the official Supervisor
  with a real Home Assistant, in any version: `--supervisor beta`.
- **There is nothing to set up.** It finds your app, builds it, starts a fresh one
  for each test, and shows the log of the app when a test fails.
- **You can look inside.** Change what the Supervisor answers, see what the app asked,
  wait for a line in the log, or read a file.

## Try it on your app

You need Docker and [uv][uv]. This tests if your app starts, stops, and opens in Home
Assistant, without writing anything:

```shell
cd my-app
uvx --with pytest-homeassistant-app pytest --pyargs pytest_homeassistant_app.basics
```

Add `--supervisor stable` to do that in a real Home Assistant.

## Write your own tests

[**The guide**][guide] has all there is to know: the fixtures, the options, and how
to test logins, services, discovery and integrations. It comes with the package:

```shell
python -m pytest_homeassistant_app
```

### On GitHub

There is an action that runs your tests, or the basics if you have none:

```yaml
- uses: actions/checkout@v7.0.1
- uses: frenck/pytest-homeassistant-app@main
  with:
    supervisor: beta # Leave this out to use the simulated Supervisor
```

### With an AI agent

The guide is written for AI agents as well. Put this in the `AGENTS.md` or
`CLAUDE.md` of your app, so they know where to look:

```markdown
The tests use pytest-homeassistant-app. Before you write or change a test, run
`python -m pytest_homeassistant_app` and read what it prints.
```

## Good to know

- Testing an app runs it. In a real Home Assistant, that happens in a privileged
  container. So only test apps you trust.
- The simulated Supervisor needs the network that Home Assistant uses for its apps. If
  that is taken, it starts a Docker of its own in a privileged container.
- A real Home Assistant needs Docker on Linux, and downloads about 1 GB each time.

## Contributing

This is an active open-source project. We are always open to people who want to
use the code or contribute to it. The [contribution guidelines][contributing] tell
how to get started, and the [AI policy][ai-policy] what we expect when you use AI.

Thank you for being involved! :heart_eyes:

## Authors & contributors

The original setup of this repository is by [Franck Nijhof][frenck].

For a full list of all authors and contributors,
check [the contributor's page][contributors].

## License

This project is licensed under the MIT License. See [LICENSE.md](LICENSE.md).

[ai-policy]: AI_POLICY.md
[contributing]: .github/CONTRIBUTING.md
[contributors]: https://github.com/frenck/pytest-homeassistant-app/graphs/contributors
[frenck]: https://github.com/frenck
[guide]: src/pytest_homeassistant_app/guide.md
[license-shield]: https://img.shields.io/github/license/frenck/pytest-homeassistant-app.svg
[project-stage-shield]: https://img.shields.io/badge/project%20stage-experimental-yellow.svg
[project-stage]: https://github.com/frenck/pytest-homeassistant-app
[tests-shield]: https://github.com/frenck/pytest-homeassistant-app/actions/workflows/tests.yaml/badge.svg
[tests]: https://github.com/frenck/pytest-homeassistant-app/actions/workflows/tests.yaml
[uv]: https://docs.astral.sh/uv/
