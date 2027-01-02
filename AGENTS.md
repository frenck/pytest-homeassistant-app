# AGENTS.md

Guidance for AI coding agents (and humans) working in this repository. This file
follows the [agents.md](https://agents.md) convention. `CLAUDE.md` is a symlink to
this file, so Claude-compatible tooling reads the same guidance.

If you are here to _test an app_ with this plugin, read
`src/pytest_homeassistant_app/guide.md` instead.

## What this project is

A pytest plugin to test Home Assistant Apps (formerly known as add-ons). It starts
an app in a container and gives tests what they need to use it from the outside. It
does that in two ways, with the same tests:

- With a simulated Supervisor: small, ready in seconds, and tests can change
  what it answers.
- With the official Supervisor and a real Home Assistant, in any version.

## Project layout

| Path                                            | Purpose                                                                                   |
| ----------------------------------------------- | ----------------------------------------------------------------------------------------- |
| `src/pytest_homeassistant_app/plugin.py`        | Where pytest starts: the options, hooks and fixtures                                      |
| `src/pytest_homeassistant_app/app.py`           | `App`: a running app, the same for both ways                                              |
| `src/pytest_homeassistant_app/start.py`         | `StartApp`: starts an app with what a test asks for                                       |
| `src/pytest_homeassistant_app/readiness.py`     | Decides when an app is ready                                                              |
| `src/pytest_homeassistant_app/supervisor.py`    | `Supervisor`: what both ways can do. `AppSetup`: how to start an app                      |
| `src/pytest_homeassistant_app/simulated/`       | The simulated Supervisor, see below                                                       |
| `src/pytest_homeassistant_app/real/`            | The real one. `run.sh` runs in a container with its own Docker, `supervisor.py` in pytest |
| `src/pytest_homeassistant_app/homeassistant.py` | A client for Home Assistant, real or simulated                                            |
| `src/pytest_homeassistant_app/http.py`          | A client for the app, for Ingress and its ports                                           |
| `src/pytest_homeassistant_app/browser.py`       | Opens pages in a real browser                                                             |
| `src/pytest_homeassistant_app/pages.py`         | Checks if everything that a page links to loads                                           |
| `src/pytest_homeassistant_app/direct.py`        | Checks if an app can be used on its own ports                                             |
| `src/pytest_homeassistant_app/access.py`        | Finds out what an app really has access to                                                |
| `src/pytest_homeassistant_app/config.py`        | Finds and reads the `config.yaml` of an app                                               |
| `src/pytest_homeassistant_app/validation.py`    | Checks that `config.yaml` the way the Supervisor does                                     |
| `src/pytest_homeassistant_app/options.py`       | The same for the options of an app                                                        |
| `src/pytest_homeassistant_app/building.py`      | Builds an app from its folder                                                             |
| `src/pytest_homeassistant_app/store.py`         | Finds the version of an app that users have now                                           |
| `src/pytest_homeassistant_app/report.py`        | Adds logs and screenshots to the report of a failed test                                  |
| `src/pytest_homeassistant_app/docker.py`        | What we need from Docker, on top of aiodocker                                             |
| `src/pytest_homeassistant_app/helpers.py`       | Waiting for something, and checking a login                                               |
| `src/pytest_homeassistant_app/basics.py`        | Tests every app should pass, that come with the package                                   |
| `src/pytest_homeassistant_app/guide.md`         | The documentation for users and their AI agents                                           |
| `src/pytest_homeassistant_app/reference.py`     | Makes the reference that is printed after the guide, from the code                        |
| `action.yml`                                    | The GitHub action, which runs the plugin from the same commit with `action.sh`            |
| `tests/`                                        | Tests that don't need Docker, with a file for each module                                 |
| `tests/example/`                                | A small app, and tests for it that run in both ways                                       |
| `tests/comparison/`                             | Checks that we validate the same as the code of the Supervisor                            |

| Path in `simulated/` | Purpose                                                                         |
| -------------------- | ------------------------------------------------------------------------------- |
| `supervisor.py`      | The part that runs in pytest: it starts containers like the Supervisor does     |
| `server.py`          | The part that runs in a container, and answers the app. It uses all files below |
| `state.py`           | What the server knows, and what tests can change                                |
| `api.py`             | The API of the Supervisor                                                       |
| `answers.py`         | What that API tells about the system and the app                                |
| `ingress.py`         | Ingress, for pages and WebSockets                                               |
| `proxy.py`           | Lets apps and tests use the API of Home Assistant                               |
| `core.py`            | What Home Assistant does: states, actions, events and users                     |
| `websocket.py`       | The WebSocket API of Home Assistant                                             |
| `homeassistant.json` | What a new Home Assistant has, recorded with `just record`                      |
| `devices.py`         | Finds out which devices the machine has                                         |

The files that the server uses are copied to its container, which doesn't have the rest of
the package. So they can only import each other.

To follow what happens in a test, start at the `app` fixture in `plugin.py`. It uses `StartApp`,
which makes an `AppSetup` and gives that to `start_app` of the Supervisor. That returns an
`App`.

## Commands: `just` is the interface

This project uses [uv](https://docs.astral.sh/uv/) for Python and
[just](https://github.com/casey/just) as the task runner. **Run `just --list` to
discover the recipes; that list is the source of truth, not this file.** Prefix it
with `uv run --no-sync` if the venv isn't activated:

```bash
uv run --no-sync just test          # seconds, without Docker
uv run --no-sync just test-docker   # about a minute, with the simulated Supervisor
uv run --no-sync just test-real     # minutes, in a real Home Assistant
uv run --no-sync just test-validation   # seconds, next to the code of the Supervisor
uv run --no-sync just check         # hooks, test and test-docker
```

`just check` is the gate to pass before calling anything done. If you changed
something in `real/` or `homeassistant.py`, `just test-real` is as well.

## Conventions

- Tests must not notice which way they run. What one of them can't do, skips the
  test and says why.
- Everything that tests can use is in `guide.md`. `tests/test_guide.py` fails if
  something is missing.
- The simulated Supervisor does what the real Supervisor and Home Assistant do, also if
  that is odd. Check their source before changing how it behaves.
- Failures are for the person testing an app: say what went wrong with the app and
  what to do about it. Use `pytest.fail` for those, and `wait_until` to wait. If a part of
  the plugin itself goes wrong, raise an exception, and use `poll` to wait.
- Everything that waits has a time limit. Unit tests have one too, as a loop that never ends
  can use up all memory of the machine.
- It's all async. Don't block the event loop, and never use a fixed sleep to wait.
- Every function and test has a docstring. That of a test says what is verified.
- All tests together cover 100% of the code. A real Home Assistant is a part of that,
  so only `just coverage` and CI can tell.

## Writing and voice

English for all public artifacts, clear and without filler. Avoid:

- Em-dashes and en-dashes anywhere. Use a period, colon, comma, or parentheses.
- "e.g.", "i.e.", "etc."; write "like", "for example", "such as".
- CAPS for emphasis (use italics); "click" as a verb (use "select").
- "HA"/"HASS"; write "Home Assistant" in full. It's "app", not "add-on".

## Gotchas

- The simulated Supervisor uses the network 172.30.32.0/23, because apps only accept
  Ingress from 172.30.32.2. If that is taken, it runs in a Docker of its own.
- The real Supervisor gets the network from NetworkManager, and tests use its API through
  the socket that is meant for Home Assistant. See `run.sh` and `connect.sh` in `real/`.
- A real Supervisor calls itself unhealthy in a container without systemd, and then
  refuses to install apps. `ignore_conditions` in `real/__init__.py` prevents that.
- The Supervisor always downloads images. Those that are only on this machine go through
  a registry that `real/` starts next to it.
- `options.py` and `validation.py` follow the schemas of the Supervisor. The examples in
  `tests/example/cases.py` run against both, and `just test-validation` compares a lot more
  values with the code of the Supervisor. Add one there when these disagree.
- `tests/example/answers.json` is what the official Supervisor answers. If a new version
  answers something else, run `just record-answers` and change `simulated/answers.py`.
- There is no official way to choose the event loop for fixtures of others, so the plugin
  sets something private of pytest-asyncio. `just test-versions newest` tells early if
  that changes.
- Home Assistant is on port 80 since 2026.12, and on 8123 before that.
- The API still has `/addons/` in its paths, although these are called apps now.
- The same app stays installed between tests in a real Home Assistant, as that is a
  lot faster. Only its data and files are removed.
