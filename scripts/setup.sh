#!/usr/bin/env bash
# Bootstrap the midea-lan development environment with uv.
#
# Prerequisite: install uv first (https://docs.astral.sh/uv/getting-started/installation/):
#   curl -LsSf https://astral.sh/uv/install.sh | sh

set -euo pipefail

cd "$(dirname "$0")/.."

if ! command -v uv >/dev/null 2>&1; then
  if command -v pipx >/dev/null 2>&1; then
    echo "Installing uv via pipx..."
    pipx install uv
  else
    echo "Error: 'uv' is not installed." >&2
    echo "Install it: curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
  fi
fi

echo "Installing project and development dependencies (.venv, Python 3.12)..."
uv sync --python 3.12

# Activate it so the tools below resolve to this project's .venv.
# shellcheck disable=SC1091
source .venv/bin/activate

# Install the git hooks (commit + commit-msg stages).
echo "Installing prek hooks..."
prek install
prek install --hook-type commit-msg

# commitlint (a commit-msg hook) needs its shared config; install it if npm exists.
if command -v npm >/dev/null 2>&1; then
  echo "Installing @commitlint/config-conventional..."
  npm install --no-fund --no-audit @commitlint/config-conventional
else
  echo "Warning: 'npm' not found - skipping @commitlint/config-conventional." >&2
  echo "         Install Node.js if the commitlint commit-msg hook fails." >&2
fi

echo ""
echo "Done. The environment is active in this shell. In new shells, activate with:"
echo "  source .venv/bin/activate      # bash/zsh"
echo "Then run tools directly, e.g.:"
echo "  python3 -m pytest ./tests/"
echo "  prek run --all-files"
