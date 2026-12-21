#!/usr/bin/env bash
# Week 3 dev container setup. Long timeouts and retries because this PC's internet is slow.
set -euo pipefail
export PIP_DEFAULT_TIMEOUT=120 PIP_RETRIES=10
export UV_HTTP_TIMEOUT=300
python3 -m pip install --user --disable-pip-version-check uv
echo "---- installed versions ----"
node --version
python3 --version
echo "Week 2 repo (read-only, for evidence): /workspaces/trp2-week2-delivery-harness"
