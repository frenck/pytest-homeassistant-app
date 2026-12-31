# Contributing

When contributing to this repository, please first discuss the change you wish
to make via issue, email, or any other method with the owners of this repository
before making a change.

Please note we have a [code of conduct][code-of-conduct]; please follow it in all
your interactions with the project.

AI tools are welcome as an aid, but you are responsible for everything you
submit: review and understand it before opening a pull request. Autonomous agents
are not allowed, and unreviewed AI output will be closed. Read the
[AI Policy][ai-policy] before contributing.

## Issues and feature requests

You've found a bug in the source code, a mistake in the documentation or maybe
you'd like a new feature? You can help us by submitting an issue to our
[GitHub Repository][github]. Before you create an issue, make sure you search
the archive, maybe your question was already answered.

Found a security vulnerability? Do not open a public issue; follow the
[security policy][security] instead.

Even better: You could submit a pull request with a fix or new feature!

## Setting up your environment

This is a Python project managed with [uv][uv] and a [just][just] task runner. To
get started:

```shell
uv sync
```

Common tasks are wrapped in `just`. Run `just` to see what is available. Before
opening a pull request, make sure the checks pass:

```shell
uv run --no-sync just check
```

That needs Docker, as most of the plugin can only be tested by testing an app
with it. That app is in `tests/example/app`, and its tests are next to it. To run
these in a real Home Assistant:

```shell
uv run --no-sync just test-real
```

## Finding out what goes wrong

Run a single test, and stop where it fails:

```shell
uv run --no-sync just test-docker -k greeting --pdb
```

Everything is still there at that point, so you can look inside with `docker ps` and
`docker logs`. If this machine has a Home Assistant too, or if you use `test-real`, the app is
in the Docker of another container:

```shell
docker ps                              # Find the container with its own Docker
docker exec <container> docker ps      # See what is in there
```

`AGENTS.md` tells what each file is for. It's for humans as well.

## Changing what tests can use

Tests should not notice which Supervisor they run with. So if you add something:

1. Add it to both, the simulated Supervisor and the real one. If one of them can't do it,
   it skips the test, and says why.
1. Use it in the tests of the example app, which run with both.
1. Describe it in `src/pytest_homeassistant_app/guide.md`, which is what people
   and AI agents learn the plugin from.

## Pull request process

1. Search our repository for open or closed [pull requests][prs] that relate
   to your submission. You don't want to duplicate effort.

1. Make sure tests cover your change and the full check suite passes locally. A
   pull request cannot be merged unless CI is green.

1. You may merge the pull request once you have the sign-off of another
   developer, or if you do not have permission to do that, you may request the
   reviewer to merge it for you.

[ai-policy]: https://github.com/frenck/pytest-homeassistant-app/blob/main/AI_POLICY.md
[code-of-conduct]: https://github.com/frenck/pytest-homeassistant-app/blob/main/.github/CODE_OF_CONDUCT.md
[github]: https://github.com/frenck/pytest-homeassistant-app/issues
[just]: https://github.com/casey/just
[prs]: https://github.com/frenck/pytest-homeassistant-app/pulls
[security]: https://github.com/frenck/pytest-homeassistant-app/blob/main/.github/SECURITY.md
[uv]: https://github.com/astral-sh/uv
