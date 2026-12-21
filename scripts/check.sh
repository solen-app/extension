#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

uv sync
bash scripts/check_no_suppression.sh
uv run --no-sync ruff format --check scripts tests
uv run --no-sync ruff check scripts tests
uv run --no-sync mypy --config-file pyproject.toml scripts tests
uv run --no-sync pytest
uv run --no-sync python scripts/browser_ext.py verify
uv run --no-sync python scripts/store_assets.py verify
