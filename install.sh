#!/usr/bin/env bash
# Compatibility wrapper: Linux setup lives in setup.sh.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
exec "$ROOT/setup.sh" "$@"
