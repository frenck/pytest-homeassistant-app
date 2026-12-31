#!/usr/bin/env bash
# Runs the tests for the GitHub action, with this version of the plugin.
set -euo pipefail

arguments=()
if [[ -n "${APP}" ]]; then
    arguments+=(--app "${APP}")
fi
if [[ -n "${IMAGE}" ]]; then
    arguments+=(--app-image "${IMAGE}")
fi
if [[ -n "${BASE}" ]]; then
    arguments+=(--app-base "${BASE}")
fi
if [[ -n "${STORE}" ]]; then
    arguments+=(--app-store "${STORE}")
fi
if [[ -n "${SUPERVISOR}" ]]; then
    arguments+=(--supervisor "${SUPERVISOR}")
fi
if [[ -n "${HOMEASSISTANT}" ]]; then
    arguments+=(--homeassistant "${HOMEASSISTANT}")
fi

# An app without tests should still pass the basics
if [[ -z "$(find . -name 'test_*.py' -not -path '*/.*' -print -quit)" ]]; then
    arguments+=(--pyargs pytest_homeassistant_app.basics)
fi

# This takes quotes into account, without running what is in there
if [[ -n "${ARGS}" ]]; then
    mapfile -t extra < <(xargs printf '%s\n' <<< "${ARGS}")
    arguments+=("${extra[@]}")
fi

exec uvx \
    --python "${PYTHON_VERSION}" \
    --with "${GITHUB_ACTION_PATH}[browser]" \
    pytest --color=yes "${arguments[@]}"
