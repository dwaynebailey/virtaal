#!/bin/bash
# Writes uv.lock's versions of the release builds' Python packages to $1,
# as pip constraints for PIP_CONSTRAINT. Needs uv.
set -eu
uv export --quiet --locked --no-hashes --no-emit-project --project "$(dirname "$0")/../.." \
    --extra spellcheck --extra termbase --group build-app -o "$1"
