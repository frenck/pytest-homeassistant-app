# pytest-homeassistant-app task runner. See every recipe with `just --list`.
#
# First time:   uv sync && source .venv/bin/activate   (then `just <recipe>`)
# Or without activating, prefix any recipe: `uv run --no-sync just <recipe>`.
#
# Recipes use the uv-managed environment and assume `just setup` has run once.
# Versions live only in pyproject.toml / uv.lock.

# Show the list of recipes.
default:
    @just --list

# Install all development dependencies into the uv-managed environment.
setup:
    uv sync

# Run the tests that don't need Docker. Extra args pass through, like `just test -k config`.
# Each test gets a few seconds, as one that never ends can use up all memory.
test *args:
    uv run --no-sync pytest -m "not docker" --timeout 20 {{args}}

# Run the same with the oldest or newest versions of what this needs: `lowest` or `newest`.
test-versions versions *args:
    uv venv --quiet --clear .venv-versions
    VIRTUAL_ENV=.venv-versions uv pip install --quiet -r pyproject.toml --extra browser "aiomqtt>=2.5" "pytest-timeout>=2.4" \
        {{ if versions == "lowest" { "--resolution=lowest-direct" } else { "--upgrade --prerelease=allow" } }}
    VIRTUAL_ENV=.venv-versions uv pip install --quiet --no-deps --editable .
    VIRTUAL_ENV=.venv-versions uv pip list
    .venv-versions/bin/pytest -m "not docker" --timeout 20 {{args}}

# Run the tests of the example app, with the simulated Supervisor. Needs Docker.
test-docker *args:
    uv run --no-sync pytest tests/example --app tests/example/app --app-store tests/example/store {{args}}

# Run the tests of the example app in a real Home Assistant, by version or channel. Needs Docker.
test-real supervisor="stable" *args:
    uv run --no-sync pytest tests/example --app tests/example/app --supervisor {{supervisor}} {{args}}

# Compare how we check `config.yaml` and options with the code of the Supervisor, from any branch.
test-validation supervisor="main" *args:
    rm -rf .venv-supervisor
    uv venv --quiet --python 3.14 .venv-supervisor
    git clone --quiet --depth 1 --branch {{supervisor}} https://github.com/home-assistant/supervisor .venv-supervisor/source
    VIRTUAL_ENV=.venv-supervisor uv pip install --quiet -r .venv-supervisor/source/requirements.txt --editable .
    PYTHONPATH=.venv-supervisor/source .venv-supervisor/bin/pytest tests/comparison {{args}}

# Record what is in the demo of Home Assistant, for the simulated Supervisor. Needs Docker.
record homeassistant="stable":
    uv run --no-sync pytest tests/example/record.py --app tests/example/app --homeassistant {{homeassistant}}

# Record what the official Supervisor answers, to compare the simulated one with. Needs Docker.
record-answers supervisor="stable":
    uv run --no-sync pytest tests/example/record_answers.py --app tests/example/app --supervisor {{supervisor}}

# Lint the code, and check how it's formatted.
lint:
    uv run --no-sync ruff check .
    uv run --no-sync ruff format --check .

# Format the code, and fix what can be fixed.
format:
    uv run --no-sync ruff check --fix .
    uv run --no-sync ruff format .

# Type-check the package with mypy and ty.
typecheck:
    uv run --no-sync mypy
    uv run --no-sync ty check

# Spell-check everything.
spellcheck:
    uv run --no-sync codespell

# Audit the GitHub Actions workflows for security issues.
zizmor:
    uv run --no-sync zizmor .github/workflows/ action.yml --persona=pedantic

# Run every hook with prek. Pass a hook id to run just one, like `just precommit prettier`.
precommit *args:
    uvx prek run {{args}} --all-files

# Measure the coverage of all tests together, which includes a real Home Assistant.
coverage:
    uv run --no-sync coverage erase
    uv run --no-sync coverage run -m pytest -m "not docker" --timeout 20
    uv run --no-sync coverage run -m pytest tests/example --app tests/example/app --app-store tests/example/store
    uv run --no-sync coverage run -m pytest tests/example --app tests/example/app --supervisor stable
    uv run --no-sync coverage combine
    uv run --no-sync coverage report

# Run everything to pass before calling something done, except for a real Home Assistant.
check: precommit test test-docker

# Remove build and tooling artifacts.
clean:
    rm -rf .venv-versions .venv-supervisor dist build .pytest_cache .ruff_cache .mypy_cache .ty htmlcov .coverage .coverage.* coverage.xml
    find . -type d -name __pycache__ -not -path "./.venv/*" -exec rm -rf {} +
